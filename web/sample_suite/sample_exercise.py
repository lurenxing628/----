"""Exercise the isolated sample using the ordinary HTTP business contracts.

No SQL, fabricated schedule, altered worker, or alternate adoption path.
Failures remain in the sample report at the stage where they happened.
"""

import json
import time
from functools import partial
from pathlib import Path
from urllib.parse import urlencode

from core.models.enums import RUN_RESULT_STATE_VALUES, RUN_TERMINAL_STATES

from .sample_constraint_checks import check_candidate, require
from .sample_exports import verify_exports
from .sample_formal_read import read_formal
from .sample_http import BASE, SampleClient, SampleProgress
from .sample_wip_exercise import (
    partial_report,
    select_partial_report_tasks,
    verify_wip_replan_flows,
)


def _query(path, values):
    return path + "?" + urlencode(values)


def _run(client, seed, progress, label):
    codes = list(seed["refs"]["batch"])
    value = dict(
        seed["schedule_window"], batch_refs=sorted(seed["refs"]["batch"][code] for code in codes), hold_window=None
    )
    preflight = client.post(BASE + "/scheduling/preflight", value)["data"]
    preview = client.post(BASE + "/scheduling/runs/preview", {"input_ref": preflight["input_ref"]})["data"]
    progress.report["current_preflight"] = {
        "label": label,
        "counts": preflight["counts"],
        "blockers": preflight["blockers"],
        "warnings": preflight["warnings"],
        "preview_capabilities": preview["capabilities"],
        "preview_blocked_reasons": preview["blocked_reasons"],
    }
    progress.save()
    require(
        preview["capabilities"]["scheduling.run"] is True,
        "真实预检不允许开始这次排产：{}".format(preview["blocked_reasons"]),
    )
    accepted = client.post(
        BASE + "/scheduling/runs",
        {
            "input_ref": preflight["input_ref"],
            "request_key": client.request_key(),
        },
        status=202,
    )
    run_ref, started = accepted["run_ref"], time.monotonic()
    deadline = started + 1800
    previous = None
    while True:
        run = client.get(BASE + "/scheduling/runs/" + run_ref)
        marker = (run["state"], run.get("progress"))
        if marker != previous:
            progress.report["current_run"] = {
                "label": label,
                "run_ref": run_ref,
                "state": run["state"],
                "progress": run.get("progress"),
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
            progress.save()
            previous = marker
        if run["state"] in RUN_TERMINAL_STATES:
            break
        require(time.monotonic() < deadline, "真实排产30分钟后仍未结束，保留该run及进度，不重复受理。")
        time.sleep(0.5)
    require(
        run["state"] in RUN_RESULT_STATE_VALUES, f"真实排产没有可读取的完成候选：{json.dumps(run, ensure_ascii=False)}"
    )
    catalog = client.get(BASE + "/scheduling/runs/" + run_ref + "/candidates?size=50")
    complete = [row for row in catalog["candidates"] if row["status"] == "completed"]
    require(complete, f"真实排产没有完整可行候选：{json.dumps(catalog, ensure_ascii=False)}")
    candidate_ref = complete[0]["candidate_ref"]
    workspace = client.document(BASE + "/scheduling/candidates/" + candidate_ref + "/workspace")
    return {
        "run": run,
        "preflight": preflight,
        "catalog": catalog,
        "candidate_ref": candidate_ref,
        "workspace": workspace,
        "selected_batch_codes": codes,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def _summary_run(artifacts):
    return {
        "run_ref": artifacts["run"]["run_ref"],
        "state": artifacts["run"]["state"],
        "elapsed_seconds": artifacts["elapsed_seconds"],
        "preflight_task_count": len(artifacts["preflight"]["tasks"]),
        "candidate_count": artifacts["catalog"]["candidate_count"],
        "candidates": artifacts["catalog"]["candidates"],
        "candidate_ref": artifacts["candidate_ref"],
        "task_count": artifacts["workspace"]["data"]["task_count"],
        "selected_batch_count": len(artifacts["selected_batch_codes"]),
        "optimizer_coverage": "本轮候选状态见真实目录记录。",
    }


def _formal(client, plan_ref, expected):
    document = read_formal(client, plan_ref, expected)
    data = document["data"]
    require(
        data["plan"]["plan_ref"] == plan_ref
        and data["plan"]["is_current_official"] is True
        and data["tasks_complete"] is True,
        "采用后的正式计划身份或完整性不成立。",
    )
    fields = ("sequence", "process_label", "quantity", "batch_quantity")
    actual = {
        row["operation_ref"]: (
            row["start"],
            row["end"],
            row["machine_ref"],
            row["operator_ref"],
            row["supplier_ref"],
            row["batch_id"],
            *(row[key] for key in fields),
        )
        for row in data["tasks"]
    }
    wanted = {
        row["operation_ref"]: (
            row["start"],
            row["end"],
            row["machine"]["ref"] if row["machine"] else None,
            row["operator"]["ref"] if row["operator"] else None,
            row["supplier"]["ref"] if row["supplier"] else None,
            row["batch_label"],
            *(row[key] for key in fields),
        )
        for row in expected
    }
    require(
        len(actual) == data["task_count"] == len(data["tasks"]) == len(wanted) == len(expected) and actual == wanted,
        "正式采用/回读改动、重复或遗漏了候选的真实任务安排。",
    )
    return document


def _conflict_trial(client, plan_ref):
    value = {"base": {"plan_ref": plan_ref}}
    preview = client.post(BASE + "/trial/drafts/preview", value)["data"]
    # 试调写入只回执标量；每次写后照页面的做法读一次草稿，取最新视图与写票。
    created = client.command_preview(BASE + "/trial/drafts", preview["preview_ref"])["data"]
    path = BASE + "/trial/drafts/" + created["draft_ref"]
    draft = client.get(path)
    internal = [row for row in draft["tasks"] if row["source"] == "internal" and row["edit_context"]["can_change"]]
    first = internal[0]
    later = next(
        row for row in internal if row["batch_id"] == first["batch_id"] and row["sequence"] > first["sequence"]
    )
    client.command_plain(
        path + "/change",
        {
            "expected_draft_revision": draft["revision"],
            "expected_plan_version": draft["baseline"]["version"],
            "task_ref": later["task_ref"],
            "machine_ref": later["machine_ref"],
            "operator_ref": later["operator_ref"],
            "start": first["start"],
            "cascade_downstream": False,
        },
    )
    changed = client.get(path)
    require(changed["validation"]["constraints_status"] == "blocked", "故意把后道提前的试调没有显示约束冲突。")
    require(
        any(row["code"] == "precedence_violation" for row in changed["validation"]["issues"]),
        "试调没有保留前后道冲突证据。",
    )
    saved = client.command_plain(
        path + "/save",
        {
            "expected_draft_revision": changed["revision"],
            "expected_plan_version": changed["baseline"]["version"],
            "name": "复杂样例 · 故意前后道冲突（未采用）",
        },
    )["data"]
    reopened = client.get(BASE + "/trial/scenarios/" + saved["scenario_ref"])
    adopted = client.post(BASE + "/trial/scenarios/" + saved["scenario_ref"] + "/adopt-preview", {})["data"]
    require(adopted["validation"]["can_adopt"] is False, "故意冲突的试调仍允许正式采用。")
    return {
        "draft_ref": draft["draft_ref"],
        "scenario_ref": saved["scenario_ref"],
        "state": "saved_not_adopted",
        "changed_operation_ref": later["operation_ref"],
        "validation": reopened["validation"],
        "adoption_validation": adopted["validation"],
    }


def _baseline_run(client, seed, progress, artifacts):
    artifacts["baseline"] = _run(client, seed, progress, "baseline")
    return _summary_run(artifacts["baseline"])


def _verify_candidate(client, seed, artifacts):
    baseline = artifacts["baseline"]
    checks = check_candidate(baseline["workspace"]["data"], seed, baseline["preflight"])
    preview = client.post(BASE + "/scheduling/candidates/" + baseline["candidate_ref"] + "/adopt-preview", {})["data"]
    require(
        preview["validation"]["can_adopt"] is True,
        "完整候选没有通过真实采用前的日历/停机/依赖/报工约束复核：{}".format(preview["validation"]),
    )
    require(preview["task_count"] == seed["counts"]["operations"], "采用复核没有覆盖全部样例工序。")
    artifacts["adoption_preview"] = preview
    return {
        "independent_checks": checks,
        "full_business_validation": preview["validation"],
        "task_count": preview["task_count"],
    }


def _adopt_candidate(client, artifacts):
    baseline = artifacts["baseline"]
    receipt = client.command_preview(
        BASE + "/scheduling/candidates/" + baseline["candidate_ref"] + "/adopt",
        artifacts["adoption_preview"]["preview_ref"],
        {"reason": "独立复杂样例真实排产验收", "declared_operator": "复杂样例验收"},
    )
    artifacts["plan_ref"] = receipt["data"]["official_plan"]["plan_ref"]
    artifacts["formal"] = _formal(client, artifacts["plan_ref"], baseline["workspace"]["data"]["tasks"])
    return {
        "result": receipt["result"],
        "receipt_ref": receipt["receipt_ref"],
        "official_plan": receipt["data"]["official_plan"],
        "task_count": artifacts["formal"]["data"]["task_count"],
    }


def _adopted_projections(client, seed, artifacts):
    plan_ref = artifacts["plan_ref"]
    dashboard = client.get(BASE + "/dashboard")
    analysis_document = client.document(_query(BASE + "/dashboard/analysis", {"plan_ref": plan_ref}))
    analysis = analysis_document["data"]
    actual = client.post(BASE + "/actual-gantt", {"plan_ref": plan_ref})["data"]
    require(dashboard["plan"]["plan_ref"] == plan_ref, "值班台没有读取刚采用的正式计划。")
    require(
        dashboard["analysis_error"] is None and dashboard["analysis"]["plan"]["plan_ref"] == plan_ref,
        "复杂样例的值班台分析没有正常读取：{}".format(dashboard["analysis_error"]),
    )
    require(
        analysis["plan"]["plan_ref"] == plan_ref
        and analysis["pagination"]["totals"]["tasks"] == seed["counts"]["operations"],
        "全局交付与产能分析没有覆盖当前真实完整正式计划。",
    )
    require(
        actual["plan"]["plan_ref"] == plan_ref and actual["task_count"] == seed["counts"]["operations"],
        "实际甘特没有读取当前正式计划的完整工序范围。",
    )
    return {
        "plan_ref": plan_ref,
        "dashboard_items": len(dashboard["items"]),
        "dashboard_categories": dashboard["categories"],
        "analysis_task_count": analysis["pagination"]["totals"]["tasks"],
        "actual_gantt_summary": {key: actual[key] for key in ("task_count", "report_count", "scope")},
        "delivery": analysis["deliveries"],
        "pressure": analysis["pressure"],
        "resource_pressure": analysis["resources"],
        "global_metrics_source": "/api/workbench/v1/dashboard/analysis",
        "global_analysis_as_of": analysis_document["meta"]["as_of"],
        "resource_count": len(artifacts["formal"]["data"]["resources"]),
    }


def _sample_exports(client, artifacts, folder):
    baseline = artifacts["baseline"]
    return {
        "candidate": verify_exports(
            client,
            baseline["workspace"],
            BASE + "/scheduling/candidates/" + baseline["candidate_ref"],
            folder,
            "baseline-candidate",
        ),
        "official": verify_exports(
            client, artifacts["formal"], BASE + "/plans/" + artifacts["plan_ref"], folder, "baseline-official"
        ),
    }


def _second_run(client, seed, progress, artifacts):
    again = _run(client, seed, progress, "existing-formal-plan-before-partial-reports")
    checks = check_candidate(again["workspace"]["data"], seed, again["preflight"])
    preview = client.post(BASE + "/scheduling/candidates/" + again["candidate_ref"] + "/adopt-preview", {})["data"]
    require(
        preview["validation"]["can_adopt"] is True and preview["task_count"] == seed["counts"]["operations"],
        "已有正式计划下的完整再次排产，没有通过真实采用复核。",
    )
    reopened = client.get(BASE + "/scheduling/candidates/" + again["candidate_ref"] + "/workspace")
    require(reopened["tasks"] == again["workspace"]["data"]["tasks"], "保存的第二轮真实候选回读不一致。")
    _formal(client, artifacts["plan_ref"], artifacts["baseline"]["workspace"]["data"]["tasks"])
    artifacts["second"] = again
    return dict(
        _summary_run(again),
        independent_checks=checks,
        adoption_validation=preview["validation"],
        candidate_reopened=True,
        formally_adopted=False,
        original_formal_plan_unchanged=True,
    )


def exercise(client, seed_state, progress):
    """Use an injected client and the caller's SampleProgress."""
    progress.report = seed_state
    progress.report.update(state="exercising", exercise_state="running")
    progress.save()
    artifacts = {}
    folder = progress.output.parent / "sample-downloads" if progress.output is not None else None
    try:
        progress.step(
            "exercise:real-preflight-worker-candidates", partial(_baseline_run, client, seed_state, progress, artifacts)
        )
        progress.step(
            "exercise:complete-candidate-constraints", partial(_verify_candidate, client, seed_state, artifacts)
        )
        progress.step("exercise:adopt-and-formal-readback", partial(_adopt_candidate, client, artifacts))
        progress.step("exercise:dashboard-gantt-delivery", partial(_adopted_projections, client, seed_state, artifacts))
        progress.step("exercise:exact-csv-xlsx-exports", partial(_sample_exports, client, artifacts, folder))
        progress.step("exercise:independent-conflict-trial", partial(_conflict_trial, client, artifacts["plan_ref"]))
        progress.step(
            "exercise:existing-formal-real-rerun", partial(_second_run, client, seed_state, progress, artifacts)
        )
        progress.step(
            "exercise:select-partial-report-tasks",
            partial(select_partial_report_tasks, client, seed_state, artifacts, progress),
        )
        reports = []
        for idx, task in enumerate(artifacts["partial_report_tasks"]):
            reports.append(
                progress.step(
                    "exercise:partial-report:" + task["batch_id"],
                    partial(partial_report, client, task, max(1, task["quantity"] // 3), recent_window=(idx == 0)),
                )
            )
        verify_wip_replan_flows(
            client,
            seed_state,
            artifacts,
            progress,
            reports,
            run_schedule=_run,
            summary_run=_summary_run,
            check_formal=_formal,
        )
        progress.report.update(
            state="complete",
            exercise_state="complete",
            official_plan_ref=artifacts["plan_ref"],
            baseline_run_ref=artifacts["baseline"]["run"]["run_ref"],
            second_run_ref=artifacts["second"]["run"]["run_ref"],
            actual_report_count=len(reports),
            completion_scope="样例初始化、既有可用流程、在制续占重排与暂停让机重排验收完成。",
        )
        progress.save()
        return progress.report
    except Exception:
        progress.report.update(state="failed", exercise_state="failed")
        progress.save()
        raise


def exercise_sample(base_url, seed_state, output):
    client = SampleClient(base_url)
    client.request_count = seed_state.get("request_count", 0)
    progress = SampleProgress(None, client)
    progress.started -= seed_state.get("elapsed_seconds", 0)
    progress.output = Path(output)
    return exercise(client, seed_state, progress)


def main(argv=None):
    """Host acceptance can reopen an existing seed without injecting it again."""
    import argparse

    parser = argparse.ArgumentParser(description="通过真实HTTP验收已注入的独立复杂样例")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--seed", required=True)
    parser.add_argument("--output")
    arguments = parser.parse_args(argv)
    source = Path(arguments.seed)
    seed = json.loads(source.read_text(encoding="utf-8"))
    report = exercise_sample(arguments.base_url, seed, arguments.output or str(source))
    print(
        json.dumps(
            {
                "state": report["state"],
                "official_plan_ref": report["official_plan_ref"],
                "actual_report_count": report["actual_report_count"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
