"""Bounded discovery of existing trial identities, independent of browser state."""

from dataclasses import dataclass
from typing import Optional

from core.models.enums import TRIAL_BASE_KIND_VALUES, TRIAL_DRAFT_STATUS_VALUES
from core.models.workbench_trial import reference, reject

SCENARIO_STATUS = "saved"
MAX_CATALOG_ROWS = 100000


@dataclass(frozen=True)
class TrialCatalogScope:
    """One directory query's admitted scope. ``collection`` is the constant of one of the two directory routes
    (``drafts``, ``scenarios``). ``page`` and ``size`` arrive as positive integers: the catalog route parses their
    query text (no sign, no leading zero) and this scope admits only their upper bounds."""

    collection: str
    status: str
    base_kind: Optional[str]
    base_ref: Optional[str]
    page: int
    size: int
    draft_ref: Optional[str]

    def __post_init__(self):
        allowed = ("all",) + (TRIAL_DRAFT_STATUS_VALUES if self.collection == "drafts" else (SCENARIO_STATUS,))
        if self.status not in allowed:
            reject("invalid_input", "列表的状态筛选不对，请重新选择。", 400)
        if self.page > MAX_CATALOG_ROWS:
            reject("invalid_input", "页码必须是 1 至 100000 的整数。", 400)
        if self.size > 50:
            reject("invalid_input", "每页条数必须是 1 至 50 的整数。", 400)
        if (self.base_kind is None) != (self.base_ref is None):
            reject("invalid_input", "按来源筛选时，来源类型和来源编号要一起选。", 400)
        if self.draft_ref is not None:
            if self.base_kind is not None:
                reject("invalid_input", "按草稿筛选和按来源筛选不能同时使用，请只选一种。", 400)
            reference(self.draft_ref)
        if self.base_kind is not None:
            if self.base_kind not in TRIAL_BASE_KIND_VALUES:
                reject("invalid_input", "基础来源类型必须为正式计划、排产候选或试调方案。", 400)
            reference(self.base_ref)

    def scope(self):
        result = {
            "source": "production",
            "kind": "trial_catalog",
            "collection": self.collection,
            "status": self.status,
            "base_kind": self.base_kind,
            "base_ref": self.base_ref,
            "size": self.size,
        }
        if self.collection == "scenarios":
            result["draft_ref"] = self.draft_ref
        return result
