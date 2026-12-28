"""从后端事实源单向生成工作台前端共享词表模块，消除前后端手抄镜像。

用法：
  python -m tools.generate_workbench_terms_js --check    # 比对，不一致退出码 1
  python -m tools.generate_workbench_terms_js --write    # 重新生成并写回
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from core.models import workbench_outsourcing, workbench_terms
from core.models.enums import (
    BATCH_PRIORITY_LABELS,
    BATCH_STATUS_LABELS,
    MACHINE_DOWNTIME_REASON_LABELS,
    MERGE_MODE_LABELS,
    OP_TYPE_CATEGORY_LABELS,
    READY_STATUS_LABELS,
    RETENTION_REASON_VALUES,
    SKILL_LEVEL_LABELS,
    SOURCE_TYPE_LABELS,
    YES_NO_LABELS,
)
from core.models.objective import OBJECTIVE_SPECS
from core.services.report.plan_labels import NOT_APPLICABLE_LABEL, UNSPECIFIED_SUPPLIER_LABEL
from core.services.workbench.facts.execution_projection import DATA_QUALITY_TEXT, EXECUTION_STATE_TEXT
from core.services.workbench.history.export import (
    HISTORY_FIELD_LABELS,
    HISTORY_PAIR_STATE_LABELS,
    HISTORY_SCORE_FIELD_LABELS,
    HISTORY_TIME_BASIS_LABELS,
)
from core.services.workbench.report.columns import DEFAULT_REPORT_TOPIC, REPORT_TOPICS
from scripts.workbench.node_runtime import select_node_runtime
from tools.long_gate_paths import resolve_repo_root

TARGET_REL = "frontend/workbench/app/shared/generated/workbench-terms.generated.js"
_HEADER = "// 由 python -m tools.generate_workbench_terms_js --write 生成，请勿手改。\n"


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _freeze_mapping(mapping: Mapping[str, str]) -> str:
    return "Object.freeze(" + _dump_json(dict(mapping)) + ")"


def _freeze_sequence(values: Sequence[str]) -> str:
    return "Object.freeze(" + _dump_json(list(values)) + ")"


def _freeze_report_topic_defs() -> str:
    items = [
        "Object.freeze(" + _dump_json({"key": key, "label": spec.title}) + ")" for key, spec in REPORT_TOPICS.items()
    ]
    return "Object.freeze([" + ", ".join(items) + "])"


def _freeze_report_topic_sorts() -> str:
    entries = [_dump_json(key) + ": " + _freeze_sequence(spec.sorts) for key, spec in REPORT_TOPICS.items()]
    return "Object.freeze({" + ", ".join(entries) + "})"


def _explicit_exports() -> List[Tuple[str, str]]:
    """显式登记前后端同源词表与常量（保留 Python 原始键序，不硬合存在场景差异的文案如 algo_mode.improve）。"""
    if tuple(workbench_terms.RETENTION_REASON_LABELS) != RETENTION_REASON_VALUES:
        raise ValueError("RETENTION_REASON_LABELS 与 RETENTION_REASON_VALUES 键序不一致")

    mapping_specs: Tuple[Tuple[str, Mapping[str, str]], ...] = (
        ("EFFORT_QUANTITY_BASIS_LABELS", workbench_terms.EFFORT_QUANTITY_BASIS_LABELS),
        ("SETUP_STATE_LABELS", workbench_terms.SETUP_STATE_LABELS),
        ("EFFORT_ROLE_LABELS", workbench_terms.EFFORT_ROLE_LABELS),
        ("PREPARATION_ALLOCATION_LABELS", workbench_terms.PREPARATION_ALLOCATION_LABELS),
        ("EFFORT_BASIS_LABELS", workbench_terms.EFFORT_BASIS_LABELS),
        ("CHANGEOVER_SIDE_LABELS", workbench_terms.CHANGEOVER_SIDE_LABELS),
        ("RESOURCE_VIEW_LABELS", workbench_terms.RESOURCE_VIEW_LABELS),
        ("DELIVERY_COMPLETION_STATE_LABELS", workbench_terms.DELIVERY_COMPLETION_STATE_LABELS),
        ("DUE_STATE_LABELS", workbench_terms.DUE_STATE_LABELS),
        ("DUE_ISSUE_LABELS", workbench_terms.DUE_ISSUE_LABELS),
        ("CANDIDATE_STATUS_LABELS", workbench_terms.CANDIDATE_STATUS_LABELS),
        ("REPORT_ACTION_LABELS", workbench_terms.REPORT_ACTION_LABELS),
        ("REPORT_SOURCE_LABELS", workbench_terms.REPORT_SOURCE_LABELS),
        ("RESOURCE_STATE_LABELS", workbench_terms.RESOURCE_STATE_LABELS),
        ("DELIVERY_RISK_LABELS", workbench_terms.DELIVERY_RISK_LABELS),
        ("EFFORT_STATE_LABELS", workbench_terms.EFFORT_STATE_LABELS),
        ("METRIC_SCOPE_LABELS", workbench_terms.METRIC_SCOPE_LABELS),
        ("DECISION_ARRANGEMENT_STATE_LABELS", workbench_terms.DECISION_ARRANGEMENT_STATE_LABELS),
        ("RECOMMENDATION_STATE_LABELS", workbench_terms.RECOMMENDATION_STATE_LABELS),
        ("DECISION_DIRECTION_LABELS", workbench_terms.DECISION_DIRECTION_LABELS),
        ("RETENTION_REASON_LABELS", workbench_terms.RETENTION_REASON_LABELS),
        ("PLAN_IMPACT_COLOR_TIER_LABELS", workbench_terms.PLAN_IMPACT_COLOR_TIER_LABELS),
        ("PLAN_IMPACT_ATTRIBUTION_LABELS", workbench_terms.PLAN_IMPACT_ATTRIBUTION_LABELS),
        ("PLAN_IMPACT_REASON_LABELS", workbench_terms.PLAN_IMPACT_REASON_LABELS),
        ("STRATEGY_ROLE_LABELS", workbench_terms.STRATEGY_ROLE_LABELS),
        ("BASELINE_KIND_LABELS", workbench_terms.BASELINE_KIND_LABELS),
        ("DELIVERY_ISSUE_LABELS", workbench_terms.DELIVERY_ISSUE_LABELS),
        ("SEARCH_STAGE_LABELS", workbench_terms.SEARCH_STAGE_LABELS),
        ("SEARCH_DEPTH_TIER_LABELS", workbench_terms.SEARCH_DEPTH_TIER_LABELS),
        ("PROCESS_FLAG_LABELS", workbench_terms.PROCESS_FLAG_LABELS),
        ("SORT_STRATEGY_LABELS", workbench_terms.SORT_STRATEGY_LABELS),
        ("DISPATCH_MODE_LABELS", workbench_terms.DISPATCH_MODE_LABELS),
        ("DISPATCH_RULE_LABELS", workbench_terms.DISPATCH_RULE_LABELS),
        ("ACTUAL_DELIVERY_COMPLETION_LABELS", workbench_terms.ACTUAL_DELIVERY_COMPLETION_LABELS),
        ("ACTUAL_DELIVERY_RISK_LABELS", workbench_terms.ACTUAL_DELIVERY_RISK_LABELS),
        ("INACTIVE_REASON_LABELS", workbench_terms.INACTIVE_REASON_LABELS),
        ("ACTUAL_GANTT_LATE_FILTER_LABELS", workbench_terms.ACTUAL_GANTT_LATE_FILTER_LABELS),
        ("ACTUAL_GANTT_FEEDBACK_FILTER_LABELS", workbench_terms.ACTUAL_GANTT_FEEDBACK_FILTER_LABELS),
        ("CALIBRATION_SORT_LABELS", workbench_terms.CALIBRATION_SORT_LABELS),
        ("OUTSOURCING_STATE_LABELS", workbench_outsourcing.STATE_LABELS),
        ("OBJECTIVE_LABELS", {key: spec.candidate_label for key, spec in OBJECTIVE_SPECS.items()}),
        ("EXECUTION_STATE_TEXT", EXECUTION_STATE_TEXT),
        ("DATA_QUALITY_TEXT", DATA_QUALITY_TEXT),
        ("BATCH_PRIORITY_LABELS", BATCH_PRIORITY_LABELS),
        ("READY_STATUS_LABELS", READY_STATUS_LABELS),
        ("BATCH_STATUS_LABELS", BATCH_STATUS_LABELS),
        ("SOURCE_TYPE_LABELS", SOURCE_TYPE_LABELS),
        ("MERGE_MODE_LABELS", MERGE_MODE_LABELS),
        ("YES_NO_LABELS", YES_NO_LABELS),
        ("SKILL_LEVEL_LABELS", SKILL_LEVEL_LABELS),
        ("OP_TYPE_CATEGORY_LABELS", OP_TYPE_CATEGORY_LABELS),
        ("MACHINE_DOWNTIME_REASON_LABELS", MACHINE_DOWNTIME_REASON_LABELS),
        ("HISTORY_PAIR_STATE_LABELS", HISTORY_PAIR_STATE_LABELS),
        ("HISTORY_TIME_BASIS_LABELS", HISTORY_TIME_BASIS_LABELS),
        ("HISTORY_FIELD_LABELS", HISTORY_FIELD_LABELS),
        ("HISTORY_SCORE_FIELD_LABELS", HISTORY_SCORE_FIELD_LABELS),
    )

    exports: List[Tuple[str, str]] = [(name, _freeze_mapping(mapping)) for name, mapping in mapping_specs]
    exports.extend(
        [
            ("OUTSOURCING_RECORDABLE_STATES", _freeze_sequence(workbench_outsourcing.RECORDABLE_STATES)),
            ("COMPARISON_BASELINE_LABEL", _dump_json(workbench_terms.COMPARISON_BASELINE_LABEL)),
            ("EMPTY_RELATION_LABEL", _dump_json(workbench_terms.EMPTY_RELATION_LABEL)),
            ("DEFAULT_SHIFT_PROFILE_LABEL", _dump_json(workbench_terms.DEFAULT_SHIFT_PROFILE_LABEL)),
            ("EMPTY_FIELD_LABEL", _dump_json(workbench_terms.EMPTY_FIELD_LABEL)),
            ("NOT_APPLICABLE_LABEL", _dump_json(NOT_APPLICABLE_LABEL)),
            ("UNSPECIFIED_SUPPLIER_LABEL", _dump_json(UNSPECIFIED_SUPPLIER_LABEL)),
            ("DEFAULT_REPORT_TOPIC", _dump_json(DEFAULT_REPORT_TOPIC)),
            ("REPORT_TOPIC_DEFS", _freeze_report_topic_defs()),
            ("REPORT_TOPIC_SORTS", _freeze_report_topic_sorts()),
        ]
    )
    return exports


def _format_with_biome(repo_root: Path, source: str) -> str:
    biome = repo_root / "scripts/workbench/node_modules/@biomejs/biome/bin/biome"
    if not biome.is_file():
        raise RuntimeError(
            "找不到仓内 Biome：请运行 npm install --prefix scripts/workbench --no-package-lock --ignore-scripts"
        )
    result = subprocess.run(
        [select_node_runtime().realpath, str(biome), "format", f"--stdin-file-path={TARGET_REL}"],
        cwd=repo_root,
        input=source,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Biome 格式化生成词表失败（exit={result.returncode}）：{detail}")
    return result.stdout


def render(repo_root: Path) -> str:
    lines = [_HEADER]
    for name, expr in _explicit_exports():
        lines.append(f"export const {name} = {expr};\n")
    return _format_with_biome(repo_root, "".join(lines))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="重新生成并写回前端共享词表模块")
    parser.add_argument("--check", action="store_true", help="比对，不一致退出码 1")
    parser.add_argument("--quiet-when-clean", action="store_true", help="check 一致时静默退出")
    parser.add_argument("--path", default=None, help="目标生成文件路径（默认仓内 workbench-terms.generated.js）")
    args = parser.parse_args(argv)
    if args.write == args.check:
        parser.error("请选 --write 或 --check 其中一个。")

    repo_root = Path(resolve_repo_root())
    target = Path(args.path) if args.path else repo_root / TARGET_REL
    expected = render(repo_root)
    current = target.read_text(encoding="utf-8") if target.is_file() else None

    if args.write:
        if current != expected:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(expected)
            print("已重新生成：" + str(target))
        else:
            print("没有变化：" + str(target))
        return 0

    if current != expected:
        print(
            "前端共享词表与后端事实源不一致（"
            + TARGET_REL
            + "）。请运行：python -m tools.generate_workbench_terms_js --write"
        )
        return 1
    if not args.quiet_when_clean:
        print("前端共享词表与后端事实源一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
