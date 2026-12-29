"""Stage C1: a trial draft of v1 where the paused remainder resumes in its free stretch and one tail row is moved a
working day later with its successors pushed along (both ``CMD_EVALUATE``), saved as a scenario and adopted as v2."""

from datetime import datetime
from typing import Any, Dict, Mapping

from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_http import BASE, SampleClient

from .facts import FieldChanges
from .field_changes import DECLARED, batches
from .invariants import check_batch_scope_and_quantities, plan_invariants, protected_facts
from .report import Summary
from .scheduling import formal_plan
from .site_targets import ShiftCalendar, SiteIndex, cascade_target


def _draft(client: SampleClient, plan_ref: str) -> str:
    value = {"base": {"plan_ref": plan_ref}}
    preview = client.post(BASE + "/trial/drafts/preview", value)["data"]
    return client.command_preview(BASE + "/trial/drafts", preview["preview_ref"])["data"]["draft_ref"]


def _row(draft: Dict[str, Any], operation_ref: str) -> Dict[str, Any]:
    return next(item for item in draft["tasks"] if item["operation_ref"] == operation_ref)


def _reschedule(
    client: SampleClient, path: str, draft: Dict[str, Any], operation_ref: str, start: datetime
) -> Dict[str, Any]:
    """Move one row of ``draft`` to ``start`` on its own machine and operator with its successors pushed along; returns
    the re-read draft and how many successors moved."""
    row = _row(draft, operation_ref)
    require(row["edit_context"]["can_change"] is True, "试调行不可调整：{}".format(row["edit_context"]))
    receipt = client.command_plain(
        path + "/change",
        {
            "expected_draft_revision": draft["revision"],
            "expected_plan_version": draft["baseline"]["version"],
            "task_ref": row["task_ref"],
            "machine_ref": row["machine_ref"],
            "operator_ref": row["operator_ref"],
            "start": start.isoformat(),
            "cascade_downstream": True,
        },
    )
    changed = client.get(path)
    moved = _row(changed, operation_ref)
    require(
        datetime.fromisoformat(moved["start"]) == start and moved["change_kind"] == "trial_edit",
        "试调行开工时间与目标不符：{} / {}".format(moved["start"], start),
    )
    return {"draft": changed, "cascaded": receipt["data"]["cascaded_successor_count"]}


def _resume_paused(client: SampleClient, path: str, changes: FieldChanges) -> Dict[str, Any]:
    """The paused remainder moved past its release into the free stretch chosen in stage C; the draft's release is the
    pause or the end of the reported history, whichever is later."""
    paused = changes.fact("paused")
    draft = client.get(path)
    release = datetime.fromisoformat(
        _row(draft, paused.operation_ref)["edit_context"]["pause_constraint"]["pause_release_at"]
    )
    require(
        release == changes.pause_release_at,
        f"试调草稿的暂停释放时刻 {release} 不等于暂停与报工结束的较晚者 {changes.pause_release_at}。",
    )
    resume = max(release, changes.resume_at)
    return dict(_reschedule(client, path, draft, paused.operation_ref, resume), start=resume)


def adopt_trial(
    client: SampleClient,
    summary: Summary,
    v1: Dict[str, Any],
    changes: FieldChanges,
    operator_capacities: Mapping[str, int],
    site_index: SiteIndex,
    calendar: ShiftCalendar,
) -> Dict[str, Any]:
    rows = v1["document"]["data"]["tasks"]
    by_batch = batches(rows)
    with summary.step("C1", "试调建稿 + 调整开工并顺延 CMD_EVALUATE") as facts:
        draft_ref = _draft(client, v1["plan"]["plan_ref"])
        path = BASE + "/trial/drafts/" + draft_ref
        resumed = _resume_paused(client, path, changes)
        tail, target = cascade_target(calendar, rows, by_batch, [fact.batch_id for fact in changes.facts])
        adjusted = _reschedule(client, path, resumed["draft"], tail["operation_ref"], target)
        require(adjusted["cascaded"] >= 1, f"调整 {tail['batch_id']}#{tail['sequence']} 没有顺延任何后道。")
        draft = adjusted["draft"]
        require(
            draft["validation"]["constraints_status"] != "blocked",
            "调整开工并顺延后的试调草稿仍有阻断：{}".format(draft["validation"]["issues"]),
        )
        facts.append("暂停余段→{:%m-%d %H:%M}".format(resumed["start"]))
        facts.append(
            "{}#{}→{:%m-%d %H:%M} 顺延后道{}".format(tail["batch_id"], tail["sequence"], target, adjusted["cascaded"])
        )
        facts.append("草稿校验 {}".format(draft["validation"]["constraints_status"]))
    with summary.step("C1", "保存方案 + 采用预览 + 发布 v2") as facts:
        saved = client.command_plain(
            path + "/save",
            {
                "expected_draft_revision": draft["revision"],
                "expected_plan_version": draft["baseline"]["version"],
                "name": "动态现场闭环 · 余段续做与调整开工并顺延",
            },
        )["data"]
        scenario = BASE + "/trial/scenarios/" + saved["scenario_ref"]
        preview = client.post(scenario + "/adopt-preview", {})["data"]
        require(
            preview["validation"]["can_adopt"] is True, "试调方案采用复核没有通过：{}".format(preview["validation"])
        )
        receipt = client.command_preview(
            scenario + "/adopt",
            preview["preview_ref"],
            {"reason": "动态现场闭环：试调顺延正式采用", "declared_operator": DECLARED},
        )
        plan = receipt["data"]["official_plan"]
        require(plan["version"] == 2, f"试调采用的正式版本不是 v2：{plan}")
        document = formal_plan(client, plan["plan_ref"], draft["tasks"])
        tasks = document["data"]["tasks"]
        pieces = check_batch_scope_and_quantities(tasks, site_index.operation_refs(), site_index.batch_quantities())
        protected = protected_facts(tasks, changes)
        verdict = plan_invariants(
            tasks,
            operator_capacities=operator_capacities,
            merged_external_groups=site_index.merged_external_groups(),
        )
        batch_refs = {row["batch_ref"] for row in draft["tasks"]}
        facts.append(
            "v2 工序{} 批次{}({}件) 实绩保护{}道".format(
                document["data"]["task_count"], len(batch_refs), pieces, protected
            )
        )
        facts.append(
            "前后道{}对 资源超容0（人员并发峰值{}）".format(
                verdict["precedence_pairs"], verdict["peak_operator_concurrency"]
            )
        )
    return {
        "plan": plan,
        "document": document,
        "scenario_ref": saved["scenario_ref"],
        "draft_ref": draft_ref,
        "batch_refs": batch_refs,
    }
