"""Strict, page-independent read scope for the master-data overview."""

from dataclasses import dataclass, field
from typing import NoReturn

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.key_sets import keys_conform
from core.shared.strict_json import load_strict_json

DOMAINS = (
    ("part", "零件"),
    ("route", "工艺路线"),
    ("opType", "工种"),
    ("equipment", "设备"),
    ("personnel", "人员"),
    ("material", "物料"),
    ("supplier", "供应商"),
    ("calendar", "日历配置"),
)
STATUS = {"attention": "待维护", "checked": "已检查", "inactive": "停用", "unknown": "未检查"}
COLUMNS = {
    "entities": (
        "business_code",
        "label",
        "domain",
        "status",
        "filled_fields",
        "checked_fields",
        "relation_count",
        "issue_count",
        "summary",
    ),
    "issues": ("business_code", "label", "domain", "status", "title", "evidence", "action", "rule"),
}


def invalid(message) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", message, 400)


def _validate_search_text(value, message):
    if type(value) is not str or len(value) > 1000 or "\x00" in value:
        invalid(message)


def _malformed_scope():
    invalid("资料总览的查询条件格式不对，请刷新页面后重试。")


def _oversized_scope():
    invalid("主数据筛选范围过长。")


def read_scope(text):
    """Duplicate keys and non-finite numbers read as a malformed scope; 65536 counts UTF-8 bytes."""
    value = load_strict_json(text, on_malformed=_malformed_scope, limit=(65536, _oversized_scope))
    allowed = {"view", "domain", "status", "query", "sort", "direction", "size", "column_filters"}
    if not keys_conform(value, (), allowed):
        invalid("资料总览的查询条件含有不支持的项，请刷新页面后重试。")
    return MasterOverviewScope(**value)


@dataclass(frozen=True)
class MasterOverviewScope:
    view: str = "issues"
    domain: str = "all"
    status: str = "all"
    query: str = ""
    sort: str = "issue_count"
    direction: str = "desc"
    size: int = 20
    column_filters: dict = field(default_factory=dict)

    def __post_init__(self):
        options = (
            (self.view, ("issues", "entities")),
            (self.domain, ("all",) + tuple(key for key, _ in DOMAINS)),
            (self.status, ("all",) + tuple(STATUS)),
            (self.sort, ("issue_count", "business_code", "label", "relation_count")),
            (self.direction, ("asc", "desc")),
        )
        if any(type(value) is not str or value not in allowed for value, allowed in options):
            invalid("资料清单、资料类别、检查状态或排序不正确，请重新选择。")
        _validate_search_text(self.query, "搜索内容最多 1000 字。")
        if type(self.size) is not int or self.size not in (20, 50, 100):
            invalid("每页只能选 20、50 或 100 条。")
        if not keys_conform(self.column_filters, (), COLUMNS[self.view]):
            invalid("资料列表的筛选列不正确，请重新选择筛选条件。")
        for value in self.column_filters.values():
            _validate_search_text(value, "列筛选内容最多 1000 字。")

    def scope(self):
        return {"kind": "master_overview", **self.values()}

    def values(self):
        return {
            "view": self.view,
            "domain": self.domain,
            "status": self.status,
            "query": self.query,
            "sort": self.sort,
            "direction": self.direction,
            "size": self.size,
            "column_filters": dict(self.column_filters),
        }
