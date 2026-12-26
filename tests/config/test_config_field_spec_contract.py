"""静态排产默认配置、14 项交付规格与归档配置准入契约。"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from dataclasses import asdict

import pytest

from core.errors import ValidationError
from core.models.calendar_periods import admit_periods
from core.models.schedule_config_runtime_snapshot import (
    HOLIDAY_DEFAULT_EFFICIENCY_BP,
    HOLIDAY_EFFICIENCY_KEY,
    build_schedule_config_snapshot,
    default_schedule_config_archive,
    default_schedule_config_snapshot,
    is_valid_archived_schedule_config,
)
from core.services.workbench.resource.calendar_admin import CalendarAdmin

_LOGGER = logging.getLogger(__name__)


def test_static_defaults_and_field_specs_contract() -> None:
    archive = default_schedule_config_archive()
    archive_keys = set(archive)
    assert len(archive_keys) == 14
    # 工序图只登记分析方式：普通链与分件准入边在构造上无环，没有环处置开关；精细计算的图派工权重是固定网格，不从配置读。
    assert {key for key in archive_keys if key.startswith("graph_")} == {"graph_analysis_mode"}

    snap = default_schedule_config_snapshot()
    assert snap.graph_analysis_mode == "on"
    assert snap.search_depth_tier == "standard"
    assert snap.objective == "min_overdue"
    assert snap.auto_assign_enabled is False
    assert snap.freeze_window_enabled is False
    assert snap.freeze_window_days == 0
    # 排产求解器不直接读取的两项（ready_weight、假期默认效率）留在 14 项静态交付规格与归档中，不进 12 字段运行快照。
    assert set(asdict(snap)) == archive_keys - {"ready_weight", HOLIDAY_EFFICIENCY_KEY}

    assert "ready_weight" in archive and archive["ready_weight"] == "0.1"
    assert archive[HOLIDAY_EFFICIENCY_KEY] == str(HOLIDAY_DEFAULT_EFFICIENCY_BP) == "8000"
    assert all(type(value) is str for value in archive.values())
    assert build_schedule_config_snapshot(archive) == snap

    # 归档默认字典每次返回独立副本，外部改写不污染静态基线。
    archive["objective"] = "min_changeover"
    assert default_schedule_config_archive()["objective"] == "min_overdue"


def test_archived_schedule_config_admission_accepts_valid_boundaries() -> None:
    base = default_schedule_config_archive()
    assert is_valid_archived_schedule_config(base) is True
    assert (
        is_valid_archived_schedule_config(
            {
                **base,
                "search_depth_tier": "deep",
                "priority_weight": "0.25",
                "due_weight": "0.5",
                "ready_weight": "0.25",
                HOLIDAY_EFFICIENCY_KEY: "1",
            }
        )
        is True
    )
    assert is_valid_archived_schedule_config({**base, HOLIDAY_EFFICIENCY_KEY: "20000"}) is True


@pytest.mark.parametrize(
    "mutator",
    [
        lambda _base: None,
        lambda _base: [],
        lambda base: {k: v for k, v in base.items() if k != "ready_weight"},
        lambda base: {k: v for k, v in base.items() if k != "sort_strategy"},
        lambda base: {**base, "extra_key": "1"},
        lambda base: {**base, HOLIDAY_EFFICIENCY_KEY: HOLIDAY_DEFAULT_EFFICIENCY_BP},
        lambda base: {**base, "objective": "invalid-objective"},
        lambda base: {**base, "priority_weight": "0.6", "due_weight": "0.5", "ready_weight": "0.1"},
        lambda base: {**base, HOLIDAY_EFFICIENCY_KEY: "0"},
        lambda base: {**base, HOLIDAY_EFFICIENCY_KEY: "20001"},
        lambda base: {**base, HOLIDAY_EFFICIENCY_KEY: "NaN"},
    ],
    ids=[
        "none",
        "list",
        "missing_ready_weight",
        "missing_sort_strategy",
        "extra_key",
        "non_str_value",
        "invalid_objective",
        "weights_sum_not_one",
        "holiday_bp_zero",
        "holiday_bp_over_max",
        "holiday_bp_nan",
    ],
)
def test_archived_schedule_config_admission_rejects_invalid_payloads(mutator) -> None:
    payload = mutator(default_schedule_config_archive())
    assert is_valid_archived_schedule_config(payload) is False


def test_build_schedule_config_snapshot_validates_missing_weights_and_holiday_efficiency() -> None:
    with pytest.raises(ValidationError) as missing_exc:
        build_schedule_config_snapshot({})
    assert missing_exc.value.field == "sort_strategy"

    base = default_schedule_config_archive()
    assert build_schedule_config_snapshot({**base, HOLIDAY_EFFICIENCY_KEY: 1}).objective == "min_overdue"
    assert build_schedule_config_snapshot({**base, HOLIDAY_EFFICIENCY_KEY: 20000}).objective == "min_overdue"

    for bad_bp in (0, 20001, "NaN", ""):
        with pytest.raises(ValidationError) as bp_exc:
            build_schedule_config_snapshot({**base, HOLIDAY_EFFICIENCY_KEY: bad_bp})
        assert bp_exc.value.field == HOLIDAY_EFFICIENCY_KEY

    with pytest.raises(ValidationError) as weight_sum_exc:
        build_schedule_config_snapshot({**base, "priority_weight": "0.5", "due_weight": "0.5", "ready_weight": "0.2"})
    assert weight_sum_exc.value.field == "权重"


def test_calendar_admin_uses_static_holiday_default_efficiency() -> None:
    default_periods = admit_periods([{"start": "08:00", "end": "16:00", "day_offset": 0}])
    with closing(sqlite3.connect(":memory:")) as conn:
        admin = CalendarAdmin(conn, _LOGGER)
        holiday = admin.build_work_calendar_from_payload(
            {
                "date": "2026-10-01",
                "day_type": "holiday",
                "periods_json": default_periods.periods_json,
            },
            default_periods=default_periods,
        )
        workday = admin.build_work_calendar_from_payload(
            {
                "date": "2026-10-02",
                "day_type": "workday",
            },
            default_periods=default_periods,
        )
    assert holiday.efficiency_bp == HOLIDAY_DEFAULT_EFFICIENCY_BP == 8000
    assert workday.efficiency_bp == 10000
    assert workday.periods_json == default_periods.periods_json
