"""Trial commands and public validation, independent of legacy plan roles."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Mapping, NoReturn, Optional

from core.models.enums import TrialBaseKind
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_BATCHES, too_many_batches
from core.models.workbench_plan_scope import parse_local_time, request_window
from core.models.workbench_run_adoption import adoption_fields
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref

# 试调草稿单份存档和已保存场景合计的字节上限。满载实测（20000 道工序、50000 条报工）：草稿 admission_json
# 123,534,806 B（约 117.8 MiB），场景合计 95,632,568 B；按 1.25 倍余量取不小于它的 2 的幂，定为 256 MiB。
MAX_TRIAL_BYTES = 256 * 1024 * 1024
CREATE = "trial.create"
REFRESH = "trial.refresh"
CHANGE = "trial.change"
SAVE = "trial.save"
SAVE_AND_ADOPT = "trial.save_and_adopt"
DISCARD = "trial.discard"
ACTIONS = (CHANGE, SAVE, DISCARD)
BASE_KIND_BY_INPUT_KEY = {
    "plan_ref": TrialBaseKind.PLAN_REF.value,
    "candidate_ref": TrialBaseKind.CANDIDATE_REF.value,
    "scenario_ref": TrialBaseKind.TRIAL_SCENARIO.value,
}
INPUT_KEY_BY_BASE_KIND = {kind: key for key, kind in BASE_KIND_BY_INPUT_KEY.items()}
SEARCH_MAX_LENGTH = 200


def is_search_text(value: Any) -> bool:
    """正式、候选甘特与试调共用的搜索词：字符串且最多 200 字（前端 shared/contract/kit.js 的 isSearchText 同一口径）。"""
    return type(value) is str and len(value) <= SEARCH_MAX_LENGTH


def public_trial_base(base_kind: str, base_ref: str) -> Dict[str, str]:
    return {INPUT_KEY_BY_BASE_KIND[base_kind]: base_ref}


def reject(code, message, status=409) -> NoReturn:
    raise WorkbenchCommandRejected(code, message, status)


def reference(value):
    if not is_ref(value):
        reject("invalid_input", "这条记录已失效，请刷新后重新选择。", 400)
    return value


def fields(value, required, optional=()):
    if not keys_conform(value, required, optional):
        reject("invalid_input", SHAPE_REJECTED, 400)


def _admit_draft_name(raw: Any) -> str:
    if type(raw) is not str or "\x00" in raw:
        reject("invalid_input", "试调草稿名称请填 1 至 120 个字或留空。", 400)
    trimmed = raw.strip()
    if len(trimmed) > 120:
        reject("invalid_input", "试调草稿名称最多 120 个字。", 400)
    return trimmed


def create_input(value):
    fields(value, ("base",), ("scope", "name"))
    base = value["base"]
    if type(base) is not dict or len(base) != 1 or next(iter(base)) not in BASE_KIND_BY_INPUT_KEY:
        reject("invalid_input", "请选择一份正式计划、候选方案或试调方案作为试调来源。", 400)
    key = next(iter(base))
    name = _admit_draft_name(value["name"]) if "name" in value else ""
    return {"base": {key: reference(base[key])}, "scope": _scope(value.get("scope", {})), "name": name}


def refresh_input(value):
    fields(value, ())
    return {}


def expected_revision_input(value: Any) -> int:
    fields(value, ("expected_revision",))
    revision = value["expected_revision"]
    if type(revision) is not int or revision < 1:
        reject("invalid_input", "请刷新试调草稿后重新预检。", 400)
    return revision


@dataclass(frozen=True)
class AdmittedTrialChange:
    task_ref: str
    start: datetime
    start_text: str
    machine_ref: Optional[str]
    operator_ref: Optional[str]
    cascade_downstream: bool

    def to_command_input(self) -> Dict[str, Any]:
        return {
            "task_ref": self.task_ref,
            "start": self.start_text,
            "machine_ref": self.machine_ref,
            "operator_ref": self.operator_ref,
            "cascade_downstream": self.cascade_downstream,
        }


def _scope(scope):
    fields(scope, (), ("range_start", "range_end", "batch_refs", "resource_type", "resource_ref", "query"))
    if any(key in scope and scope[key] is None for key in ("range_start", "range_end")):
        reject("invalid_input", "显示范围起止时间必须同时填写。", 400)
    request_window(
        scope.get("range_start"),
        scope.get("range_end"),
        missing_message="显示范围起止时间必须同时填写。",
        order_message="显示范围开始必须早于结束。",
    )
    if "batch_refs" in scope:
        if type(scope["batch_refs"]) is not list:
            reject("invalid_input", "请从批次列表里勾选批次。", 400)
        if len(scope["batch_refs"]) > MAX_WINDOW_BATCHES:
            reject("invalid_input", too_many_batches(MAX_WINDOW_BATCHES), 400)
        scope = dict(scope, batch_refs=sorted(set(reference(ref) for ref in scope["batch_refs"])))
    if "resource_type" in scope and scope["resource_type"] not in ("machine", "operator", "batch"):
        reject("invalid_input", "资源视图类型无效。", 400)
    if "resource_ref" in scope:
        reference(scope["resource_ref"])
        if "resource_type" not in scope:
            reject("invalid_input", "资源范围需要明确类型。", 400)
    if "query" in scope and not is_search_text(scope["query"]):
        reject("invalid_input", "搜索内容无效。", 400)
    return scope


def change_input(value) -> AdmittedTrialChange:
    fields(value, ("task_ref", "machine_ref", "operator_ref", "start", "cascade_downstream"))
    cascade_downstream = value["cascade_downstream"]
    if type(cascade_downstream) is not bool:
        reject("invalid_input", "是否顺延后道工序必须明确选择。", 400)
    start_text = value["start"]
    start = parse_local_time(start_text)
    return AdmittedTrialChange(
        task_ref=reference(value["task_ref"]),
        start=start,
        start_text=start_text,
        machine_ref=reference(value["machine_ref"]) if value["machine_ref"] is not None else None,
        operator_ref=reference(value["operator_ref"]) if value["operator_ref"] is not None else None,
        cascade_downstream=cascade_downstream,
    )


def _admit_scenario_name(raw: Any) -> Optional[str]:
    if type(raw) is not str or "\x00" in raw:
        return None
    trimmed = raw.strip()
    if not trimmed or len(trimmed) > 120:
        return None
    return trimmed


def save_input(value):
    fields(value, ("name",))
    name = _admit_scenario_name(value["name"])
    if name is None:
        reject("invalid_input", "试调方案名称请填 1 至 120 个字。", 400)
    return {"name": name}


def save_and_adopt_input(value) -> Dict[str, str]:
    """Combined scenario name and official adoption input (retired ``confirm`` key is rejected)."""
    if not keys_conform(value, ("name", "declared_operator"), ("reason",)):
        reject("invalid_input", "保存并采用只收方案名称、经办人和选填的采用原因，不要带其他内容。", 400)
    name = _admit_scenario_name(value["name"])
    if name is None:
        raise WorkbenchCommandRejected(
            "invalid_input",
            "试调方案名称请填 1 至 120 个字。",
            422,
            fields=("name",),
        )
    return {"name": name, **adoption_fields(value, default_reason="正式采用试调方案")}


def discard_input(value):
    fields(value, ("confirm",))
    if value["confirm"] is not True:
        reject("invalid_input", "请明确确认放弃指定草稿。", 400)
    return {"confirm": True}


def issue(
    code, message, task_ref=None, related_task_ref=None, severity="blocker", *, operation_ref: Optional[str] = None
):
    result = {"code": code, "message": message, "severity": severity}
    if task_ref is not None:
        result["task_ref"] = task_ref
    if related_task_ref is not None:
        result["related_task_ref"] = related_task_ref
    if operation_ref is not None:
        result["operation_ref"] = operation_ref
    return result


def validation(issues):
    state = "blocked" if any(row["severity"] == "blocker" for row in issues) else "warning" if issues else "valid"
    return {"constraints_status": state, "issues": issues}


ARRANGEMENT_GEOMETRY_KEYS = (
    "machine_ref",
    "operator_ref",
    "machine_id",
    "operator_id",
    "start",
    "end",
)


def same_arrangement(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Whether two arrangements hold the exact same resource refs/ids and interval endpoints."""
    return all(left[key] == right[key] for key in ARRANGEMENT_GEOMETRY_KEYS)


def same_baseline_version(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Whether two official plan baselines refer to the exact same published plan identity and version."""
    return (left["plan_ref"], left["version"]) == (right["plan_ref"], right["version"])


def draft_head_snapshot(header: Mapping[str, Any]) -> Dict[str, Any]:
    """Three-scalar draft head snapshot shared by catalog discard tickets and detail staged-write head checks."""
    return {
        "draft_ref": header["draft_ref"],
        "revision": header["revision"],
        "status": header["status"],
    }


def draft_write_snapshot(
    header: Mapping[str, Any],
    *,
    baseline_ref: Optional[str],
    baseline_version: Optional[int],
) -> Dict[str, Any]:
    """Five-scalar write-context snapshot shared by ordinary draft writes, refresh head check, and save-and-adopt."""
    return {
        **draft_head_snapshot(header),
        "baseline_ref": baseline_ref,
        "baseline_version": baseline_version,
    }
