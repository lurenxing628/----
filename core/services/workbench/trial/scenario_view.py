"""A saved scenario's read view: what its read transaction read (``LoadedScenario``), projected after it ends."""

from typing import Any, Dict, List, NamedTuple

from core.models.workbench_run_effort import public_effort_ledger
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
from core.services.workbench.facts.trial_policy import root_base
from core.services.workbench.facts.trial_scenario_archive import SavedTrialScenario, saved_effective_members
from data.repositories.workbench_trial_repo import ChangeRow, public_change_history

from .arrangements import TrialLabels
from .capacity import trial_capacity
from .constraints import build_archived_trial_intervals
from .impacts import impact_color_summary, project_trial_impact_row
from .occupancy import admission_actuals, closed_out_actuals
from .preparation import (
    apply_changeovers,
    apply_preparation,
    effective_closed_out_unarranged_refs,
    preparation_projection,
    saved_scenario_execution,
    trial_changeovers,
)
from .projection import (
    comparison_from_impacts,
    public_scenario_resources,
    scenario_tasks,
)


class LoadedScenario(NamedTuple):
    """A saved scenario, its persisted impacts, its draft's stored changes through the scenario's revision, and its
    machine/operator business-code map resolved in the read snapshot."""

    scenario: SavedTrialScenario
    impacts: List[Dict[str, Any]]
    change_rows: List[ChangeRow]
    resource_codes: Dict[str, str]


def scenario_view(loaded: LoadedScenario) -> Dict[str, Any]:
    """The saved scenario's projection, built with no transaction open from what its read transaction read
    (``WorkbenchTrialService.load_scenario``)."""
    scenario, persisted_impacts = loaded.scenario, loaded.impacts
    saved, head, projected, saved_resources, origin = (
        scenario.saved,
        scenario.head,
        scenario.rows,
        scenario.resources,
        scenario.origin,
    )
    admission = head["admission"]
    contexts = origin.contexts(projected)
    # 保存时仍有效的行与成员：资源占用、换型与准备工时的当前侧只算它们，与保存那次核对同一范围。
    active_rows, active_refs, effective_refs = saved_effective_members(saved, projected, origin)
    saved_exec = saved_scenario_execution(saved, projected)
    trial_intervals = build_archived_trial_intervals(
        projected, origin, saved=saved, execution=saved_exec, active_refs=active_refs
    )
    # The scenario and its resources were read for this request only; the result is built on them.
    closed_out = closed_out_actuals(origin)
    result = saved
    # 对比汇总按保存时落盘的持久影响账单重建；换型与资源占用的当前侧按保存时仍有效的成员重算：
    # 没有试调行的结案成员实绩照常占用设备，换型的前序还读当前侧没有行的全部准入完工实绩（occupancy.admission_actuals）。
    result["comparison"] = comparison_from_impacts(persisted_impacts)
    root = root_base(admission)
    nav_ctx: Dict[str, Any] = {"plan_ref": root["plan_ref"]} if "plan_ref" in root else {}
    result["impacts"] = [
        project_trial_impact_row(row, nav_context=nav_ctx, basis="trial_saved") for row in persisted_impacts
    ]
    result["impact_summary"] = impact_color_summary(persisted_impacts)
    member_ids = {ref: ctx["operation"]["id"] for ref, ctx in contexts.items()}
    before_efforts = origin.before_efforts
    saved_efforts = saved_operation_efforts(
        saved["operation_effort"], identities=member_ids, on_corrupt=invalid_trial_snapshot
    )
    labels = TrialLabels.saved(origin, saved_resources)
    result["tasks"] = scenario_tasks(
        saved,
        projected,
        origin,
        trial_intervals=trial_intervals,
        active_refs=active_refs,
        effective_refs=effective_refs,
        saved_efforts=saved_efforts,
        labels=labels,
        resource_codes=loaded.resource_codes,
    )
    apply_changeovers(
        result["comparison"],
        trial_changeovers(
            projected,
            labels,
            arranged_refs=origin.arranged_refs,
            trial_intervals=trial_intervals,
            active_rows=active_rows,
            active_refs=active_refs,
            actuals=admission_actuals(origin, active_refs),
        ),
        resource_codes=loaded.resource_codes,
    )
    result["resources"] = public_scenario_resources(saved_resources)
    pairs, preparation = preparation_projection(
        admission,
        before_efforts,
        saved_efforts,
        current_execution=saved_exec,
        current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
        contexts=contexts,
        effective_refs=effective_refs,
        exit_reasons=origin.exit_reasons,
        closed_out_unarranged_refs=effective_closed_out_unarranged_refs(contexts, effective_refs, saved_exec),
        trial_rows=trial_intervals.rows,
    )
    # 未安排清单与范围是否完整沿用保存时按当时现场核对的结果（含已删除或被替换的原因），只补回各道工时。
    apply_preparation(result["tasks"], result["unplanned_operations"], pairs)
    result["comparison"]["preparation_common"] = preparation
    capacity = trial_capacity(
        origin.calendar_tables,
        source_ref={"kind": "trial_draft", "draft_ref": head["draft_ref"]},
        trial_intervals=trial_intervals,
        active_rows=active_rows,
        closed_out=closed_out,
    )
    result["capacity"] = capacity
    result["time_scope"] = {
        "start": capacity["start"],
        "end": capacity["end"],
        "time_basis": "factory_local",
        "selection": "complete_base",
    }
    result["operation_effort"] = public_effort_ledger(saved["operation_effort"])
    result["change_history"] = public_change_history(loaded.change_rows)
    result.pop("freeze_policy")
    result.pop("unplanned_execution")
    result.pop("continuation_tails")
    result.pop("merged_cycles")
    result.pop("admitted_paused_refs")
    return result
