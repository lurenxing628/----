"""运行候选与试调方案共用的批次级影响账单。

一行是一个方案（``target``）相对一份对照基准（``reference``）里某一批次的影响；主键即账单身份。没有对照基准时
``reference_kind = 'none'``、``reference_ref = ''``。主键前缀覆盖按方案与对照基准整份读取。
"""

from __future__ import annotations

from typing import Dict

from core.models.enums import (
    PLAN_IMPACT_COLOR_TIER_VALUES,
    PLAN_IMPACT_REFERENCE_KIND_VALUES,
    PLAN_IMPACT_TARGET_KIND_VALUES,
    count_check,
    enum_check,
    flag_check,
    nullable_signed_span_us_check,
)


def plan_impacts_objects() -> Dict[str, str]:
    return {
        "WorkbenchPlanImpacts": f"""CREATE TABLE WorkbenchPlanImpacts (
            target_kind TEXT NOT NULL {enum_check("target_kind", PLAN_IMPACT_TARGET_KIND_VALUES)},
            target_ref TEXT NOT NULL,
            reference_kind TEXT NOT NULL {enum_check("reference_kind", PLAN_IMPACT_REFERENCE_KIND_VALUES)},
            reference_ref TEXT NOT NULL DEFAULT '',
            batch_ref TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            plan_code TEXT,
            part_no TEXT NOT NULL,
            part_name TEXT,
            due_date TEXT,
            is_pinned INTEGER NOT NULL {flag_check("is_pinned")},
            color_tier TEXT NOT NULL {enum_check("color_tier", PLAN_IMPACT_COLOR_TIER_VALUES)},
            old_finish_at TEXT,
            new_finish_at TEXT,
            shift_us INTEGER {nullable_signed_span_us_check("shift_us")},
            slack_us INTEGER {nullable_signed_span_us_check("slack_us")},
            machine_change_count INTEGER NOT NULL DEFAULT 0 {count_check("machine_change_count")},
            attribution_kind TEXT,
            reason_code TEXT,
            details_json TEXT NOT NULL,
            PRIMARY KEY (target_kind, target_ref, reference_kind, reference_ref, batch_ref),
            CHECK((reference_kind = 'none') = (reference_ref = '')),
            FOREIGN KEY(batch_ref) REFERENCES WorkbenchEntityRefs(ref)
        )""",
    }
