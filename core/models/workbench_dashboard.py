"""Dashboard wire contract. Handling state never stands in for risk evaluation."""

from dataclasses import dataclass
from typing import Any, Dict, NoReturn, Optional

from core.models.enums import DASHBOARD_ITEM_CATEGORY_VALUES
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.pagination import page_count
from core.shared.refs import is_ref

# 全库计数上限：齐套视图的批次、外协登记对应的值班台条目、已存的处置记录、外协评估缺口与观察。外协那几项来自
# 外协模块按 workbench_outsourcing.MAX_ROWS 读出的全库数，两处同值。
MAX_ROWS = 20000
MAX_FACT_ROWS = 50000
MAX_BYTES = 8 * 1024 * 1024
# 库里登记处置条目的五类，加上只读的候选方案风险类。
CATEGORIES = DASHBOARD_ITEM_CATEGORY_VALUES + ("candidate",)
STATUSES = ("new", "following", "awaiting_verification", "closed")
STATUS_LABELS = dict(zip(STATUSES, ("待分析", "跟进中", "待验证", "已关闭")))
HANDLING_FIELDS = (
    "owner",
    "deadline",
    "action",
    "remark",
    "completed_at",
    "completion_evidence",
    "evidence_reference_text",
    "evidence_ref",
)


def reference(value):
    if not is_ref(value):
        raise WorkbenchCommandRejected("entity_not_found", "这条记录已失效，请刷新后重新选择。", 404)
    return value


def reject_query_too_large() -> NoReturn:
    raise WorkbenchCommandRejected("query_too_large", "值班台完整来源超过读取上限，未截断或改报零风险。", 413)


def bounded(value, limit=MAX_ROWS):
    if len(value) > limit:
        reject_query_too_large()
    return value


def empty_handling() -> Dict[str, Any]:
    return dict(status="new", **{key: None for key in HANDLING_FIELDS})


@dataclass(frozen=True)
class DashboardQuery:
    category: str = "all"
    status: str = "all"
    query: str = ""
    sort: str = "subject"
    direction: str = "asc"
    number: int = 1
    size: int = 20
    source: str = "production"

    def __post_init__(self):
        if (
            self.source != "production"
            or self.category not in ("all",) + CATEGORIES
            or self.status not in ("all", "open") + STATUSES
            or self.sort not in ("subject", "category", "status", "deadline")
            or self.direction not in ("asc", "desc")
            or type(self.query) is not str
            or len(self.query) > 200
            or "\x00" in self.query
            or type(self.number) is not int
            or not 1 <= self.number <= 100000
            or type(self.size) is not int
            or not 1 <= self.size <= 100
        ):
            raise WorkbenchCommandRejected("invalid_input", "值班台筛选或分页参数无效。", 400)

    def scope(self):
        return {
            "kind": "dashboard",
            "source": self.source,
            "category": self.category,
            "status": self.status,
            "query": self.query.strip(),
            "sort": self.sort,
            "direction": self.direction,
            "size": self.size,
        }


@dataclass(frozen=True)
class DashboardAnalysisQuery:
    section: str = "delivery"
    number: int = 1
    size: int = 20
    resource_ref: Optional[str] = None
    locate_batch_ref: Optional[str] = None

    def __post_init__(self):
        if (
            self.section
            not in ("overview", "delivery", "timeline", "actual", "downtime", "material", "pressure", "resource_days")
            or type(self.number) is not int
            or not 1 <= self.number <= 100000
            or type(self.size) is not int
            or not 1 <= self.size <= 100
        ):
            raise WorkbenchCommandRejected("invalid_input", "影响分析的分页范围无效，请重新选择。", 400)
        if self.section == "resource_days":
            reference(self.resource_ref)
        elif self.resource_ref is not None:
            raise WorkbenchCommandRejected("invalid_input", "只有资源逐日明细可以指定资源。", 400)
        if self.locate_batch_ref is not None:
            if self.section != "timeline":
                raise WorkbenchCommandRejected("invalid_input", "只有计划时间轴可以定位批次。", 400)
            reference(self.locate_batch_ref)

    def scope(self, plan_ref):
        # Locating a batch resolves a page within the same complete source scope.
        return {
            "kind": "dashboard-analysis",
            "plan_ref": plan_ref,
            "section": self.section,
            "size": self.size,
            "resource_ref": self.resource_ref,
        }


def page(items, number, size, sort):
    total = len(items)
    pages = page_count(total, size)
    if number > pages:
        raise WorkbenchCommandRejected("invalid_input", "页码超出原读取范围，未跳回第一页。", 400)
    return items[(number - 1) * size : number * size], {
        "number": number,
        "size": size,
        "total": total,
        "pages": pages,
        "sort": sort,
    }
