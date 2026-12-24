"""Inspect stored global dates only, without filling defaults or extending a range."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.models.calendar_periods import decode_period_facts
from core.models.content import StoredJsonCorrupt
from core.models.duration import bp_to_ratio
from core.shared.stored_dates import stored_date

from .overview_facts import plain
from .overview_graph import text

if TYPE_CHECKING:
    from .overview_graph import MasterOverviewGraph

#: 类型与两项许可由存储值域约束保证只有这几个代号，直接查表。
VALUE_TEXT = {"workday": "工作日", "holiday": "节假日", "yes": "允许", "no": "不允许"}


def add_calendar(graph: MasterOverviewGraph):
    for row in graph.facts.rows("WorkCalendar"):
        day = plain(row["date"])
        entity = graph.add("calendar", row["date"], day, "全局工作日历")
        valid = stored_date(day) is not None
        graph.field(entity, "日期", day, valid=valid)
        if not valid:
            evidence = (
                "这一天的日期还没有填写，请按年-月-日格式填写。"
                if day is None or day == ""
                else "资料里记的日期是「" + text(day) + "」，不是年-月-日格式。"
            )
            graph.issue(entity, "calendar.date", "日历日期无效", evidence)
            entity["target"]["unavailable_reason"] = "这一天的日期填得不对，无法定位到对应月份，请先核对资料里的日期。"
        for key, label in (
            ("day_type", "日期类型"),
            ("allow_normal", "允许普通任务"),
            ("allow_urgent", "允许紧急任务"),
        ):
            graph.field(entity, label, VALUE_TEXT[row[key]])
        graph.field(entity, "效率系数", bp_to_ratio(row["efficiency_bp"]))
        _periods(graph, entity, row)
        graph.field(entity, "备注", row["remark"], required=False)


def _periods(graph: MasterOverviewGraph, entity, row):
    # 资料总览是核对资料的入口，坏数据下也要能打开：只把读不出来的时段记成这一天的问题，别的错误照常上抛。
    try:
        facts = decode_period_facts(row["periods_json"])
    except StoredJsonCorrupt:
        graph.issue(entity, "calendar.periods_invalid", "工作时段无效", "工作时段格式无效，请重新检查并保存。")
        return
    label = "、".join(
        ("次日 " if p["day_offset"] else "")
        + p["start"]
        + " 至 "
        + ("次日 " if p["end"] <= p["start"] else "")
        + p["end"]
        for p in facts.periods
    )
    graph.field(entity, "实际工作时段", label or "无工作时段", required=False)
    graph.field(entity, "可排工时（小时）", facts.hours, required=False)
