"""Trial commands and public validation, independent of legacy plan roles."""

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, NoReturn, Optional

from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_BATCHES, too_many_batches
from core.models.workbench_plan_scope import parse_local_time, request_window
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref

# 试调草稿单份存档和已保存场景合计的字节上限。满载实测（20000 道工序、50000 条报工）：草稿 admission_json
# 123,534,806 B（约 117.8 MiB），场景合计 95,632,568 B；按 1.25 倍余量取不小于它的 2 的幂，定为 256 MiB。
MAX_TRIAL_BYTES = 256 * 1024 * 1024
CREATE = "trial.create"
CHANGE = "trial.change"
SAVE = "trial.save"
DISCARD = "trial.discard"
ACTIONS = (CHANGE, SAVE, DISCARD)
ADOPTION_STALENESS_CODES = frozenset(("trial_facts_changed", "trial_baseline_changed"))


def reject(code, message, status=409) -> NoReturn:
    raise WorkbenchCommandRejected(code, message, status)


def reference(value):
    if not is_ref(value):
        reject("invalid_input", "这条记录已失效，请刷新后重新选择。", 400)
    return value


def fields(value, required, optional=()):
    if not keys_conform(value, required, optional):
        reject("invalid_input", SHAPE_REJECTED, 400)


def create_input(value):
    fields(value, ("base",), ("scope",))
    base = value["base"]
    if type(base) is not dict or set(base) not in ({"plan_ref"}, {"candidate_ref"}):
        reject("invalid_input", "必须明确选择一个 plan_ref 或 candidate_ref，不能混用或改查最新计划。", 400)
    key = next(iter(base))
    return {"base": {key: reference(base[key])}, "scope": _scope(value.get("scope", {}))}


@dataclass(frozen=True)
class AdmittedTrialChange:
    task_ref: str
    start: datetime
    start_text: str
    machine_ref: Optional[str]
    operator_ref: Optional[str]

    def to_command_input(self) -> Dict[str, Optional[str]]:
        return {
            "task_ref": self.task_ref,
            "start": self.start_text,
            "machine_ref": self.machine_ref,
            "operator_ref": self.operator_ref,
        }


def _scope(scope):
    fields(scope, (), ("range_start", "range_end", "batch_refs", "resource_type", "resource_ref", "query"))
    if any(key in scope and scope[key] is None for key in ("range_start", "range_end")):
        reject("invalid_input", "显示范围起止时间必须一起提供。", 400)
    request_window(
        scope.get("range_start"),
        scope.get("range_end"),
        missing_message="显示范围起止时间必须一起提供。",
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
    if "query" in scope and (type(scope["query"]) is not str or len(scope["query"]) > 200):
        reject("invalid_input", "搜索内容无效。", 400)
    return scope


def change_input(value) -> AdmittedTrialChange:
    fields(value, ("task_ref", "machine_ref", "operator_ref", "start"))
    start_text = value["start"]
    start = parse_local_time(start_text)
    return AdmittedTrialChange(
        task_ref=reference(value["task_ref"]),
        start=start,
        start_text=start_text,
        machine_ref=reference(value["machine_ref"]) if value["machine_ref"] is not None else None,
        operator_ref=reference(value["operator_ref"]) if value["operator_ref"] is not None else None,
    )


def save_input(value):
    fields(value, ("name",))
    name = value["name"]
    if type(name) is not str:
        reject("invalid_input", "试调方案名称请填 1 至 120 个字。", 400)
    trimmed = name.strip()
    if not trimmed or len(trimmed) > 120:
        reject("invalid_input", "试调方案名称请填 1 至 120 个字。", 400)
    return {"name": trimmed}


def discard_input(value):
    fields(value, ("confirm",))
    if value["confirm"] is not True:
        reject("invalid_input", "请明确确认放弃指定草稿。", 400)
    return {"confirm": True}


def issue(code, message, task_ref=None, related_task_ref=None, severity="blocker"):
    result = {"code": code, "message": message, "severity": severity}
    if task_ref is not None:
        result["task_ref"] = task_ref
    if related_task_ref is not None:
        result["related_task_ref"] = related_task_ref
    return result


def validation(issues):
    state = "blocked" if any(row["severity"] == "blocker" for row in issues) else "warning" if issues else "valid"
    return {"constraints_status": state, "issues": issues}
