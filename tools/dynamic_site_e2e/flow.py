"""The probe's full lifecycle in order:
A static build & preflight -> B first adoption v1 -> C field changes & urgent -> C1 trial v2 ->
C2-pre colliding Downtime #1 -> C2 replan v3 (1->0) -> C3 Gantt/capacity/history/18-sheet exports ->
C4 outsourcing/reports/calibration + Downtime #2 + batch withdrawal (1->0) -> read-only SQLite ledger."""

from datetime import date, datetime
from datetime import time as day_time
from pathlib import Path
from typing import Any, Dict, Mapping

from tools.wufenchang_demo.builder import build_database
from web.sample_suite.sample_constraint_checks import check_candidate, require
from web.sample_suite.sample_http import BASE, SampleClient

from .field_changes import apply_field_changes
from .invariants import check_batch_scope_and_quantities, check_candidate_external_groups, plan_invariants
from .ledger import reconcile_ledger
from .post_adoption import run_post_adoption_closure
from .readouts import reconcile_readouts
from .replan import register_colliding_downtime, replan_with_chassis
from .report import Summary
from .scheduling import adopt_candidate, formal_plan, preflight, recommended, solve
from .site import FactoryClock, served_site
from .site_targets import ShiftCalendar, SiteIndex
from .trial_flow import adopt_trial

EXPECTED_COUNTS = {"Parts": 31, "Batches": 93, "BatchOperations": 858}
FAST_TIER = "fast"
#: 首版排产在排产起日开班前做：此刻所有计划都在未来。
FIRST_RUN_TIME = day_time(7, 0)


def build_stage(summary: Summary, database: Path, start: date, work_dir: Path) -> Dict[str, Any]:
    """The build summary with the injected ``seed``; the build's intermediate directory lives in ``work_dir``."""
    with summary.step("A", "建五分厂样板库（真实写入流程）") as facts:
        built = build_database(str(database), start.isoformat(), work_parent=work_dir, include_seed=True)
        counts = built["counts"]
        require(
            all(counts[name] == value for name, value in EXPECTED_COUNTS.items()),
            f"样板库计数不符：{ ({name: counts[name] for name in EXPECTED_COUNTS}) }",
        )
        facts.append("零件{Parts} 批次{Batches} 工序{BatchOperations}".format(**counts))
        facts.append("起日{} 请求{}".format(built["seed"]["schedule_window"]["start_date"], built["request_count"]))
    return built


def check_stage(client: SampleClient, summary: Summary) -> Dict[str, Any]:
    with summary.step("A", "值班台 + 排产预检 CMD_PREFLIGHT") as facts:
        dashboard = client.get(BASE + "/dashboard")
        require(
            dashboard["plan"] is None and dashboard["analysis"]["state"] == "no_official_plan",
            "首版排产前值班台已有正式计划：{}".format(dashboard["plan"]),
        )
        remembered = client.get(BASE + "/scheduling/preferences")["input"]
        checked = preflight(client, dict(remembered, search_depth_tier=FAST_TIER))
        counts = checked["counts"]
        require(
            counts["selected_batches"] == EXPECTED_COUNTS["Batches"]
            and counts["selected_tasks"] == EXPECTED_COUNTS["BatchOperations"],
            f"首版预检没有纳入全部批次与工序：{counts}",
        )
        facts.append("值班台待办{}".format(len(dashboard["items"])))
        facts.append("纳入批次{} 工序{} 无阻断".format(counts["selected_batches"], counts["selected_tasks"]))
    return checked


def _operator_capacities(seed: Dict[str, Any]) -> Dict[str, int]:
    refs = seed["refs"]["operator"]
    return {
        refs[op["business_code"]]: op["fields"]["max_concurrent_machines"]
        for op in seed["blueprint"]["resources"]["operators"]
    }


def first_adoption(
    client: SampleClient,
    summary: Summary,
    seed: Dict[str, Any],
    checked: Dict[str, Any],
    operator_capacities: Mapping[str, int],
    site_index: SiteIndex,
) -> Dict[str, Any]:
    merged_groups = site_index.merged_external_groups()
    with summary.step("B", "首版排产运行 CMD_SOLVE") as facts:
        run = solve(client, checked["input_ref"])
        chosen = recommended(client, run["run_ref"])
        facts.append(
            "运行{} 候选{} 推荐工序{}".format(
                run["state"], chosen["candidate_count"], chosen["workspace"]["data"]["task_count"]
            )
        )
    with summary.step("B", "推荐候选独立核对 + 采用发布 v1") as facts:
        candidate = chosen["workspace"]["data"]
        checks = check_candidate(candidate, seed, checked)
        merged_members = check_candidate_external_groups(candidate["tasks"], merged_groups)
        plan = adopt_candidate(client, chosen["candidate_ref"], "动态现场闭环：首版正式采用")
        require(plan["version"] == 1, f"首版采用的正式版本不是 v1：{plan}")
        document = formal_plan(client, plan["plan_ref"], candidate["tasks"])
        tasks = document["data"]["tasks"]
        pieces = check_batch_scope_and_quantities(tasks, site_index.operation_refs(), site_index.batch_quantities())
        verdict = plan_invariants(tasks, operator_capacities=operator_capacities, merged_external_groups=merged_groups)
        facts.append("v1 工序{} 批次93({}件)".format(document["data"]["task_count"], pieces))
        facts.append(
            "超容0（并发峰值{}）前后道{}对 合并外协{}组({}道)".format(
                checks["peak_operator_concurrency"],
                checks["precedence_checks"],
                checks["merged_external_cycles"],
                merged_members,
            )
        )
        facts.append("分段复核{}段".format(verdict["segments"]))
    return {"run": run, "candidate": chosen, "plan": plan, "document": document}


def run_probe(work_dir: Path, start: date, summary: Summary) -> None:
    """Run stages A, B, C, C1, C2, C3, C4 and read-only ledger against a database built in ``work_dir``."""
    database = work_dir / "db" / "aps.db"
    built = build_stage(summary, database, start, work_dir)
    seed = built["seed"]
    site_index = SiteIndex(seed)
    operator_capacities = _operator_capacities(seed)
    effective_start = date.fromisoformat(seed["schedule_window"]["start_date"])
    clock = FactoryClock(datetime.combine(effective_start, FIRST_RUN_TIME))
    with served_site(database, work_dir, clock) as client:
        calendar = ShiftCalendar(client)
        checked = check_stage(client, summary)
        v1 = first_adoption(client, summary, seed, checked, operator_capacities, site_index)
        changes = apply_field_changes(client, summary, clock, effective_start, v1, site_index, calendar)
        v2 = adopt_trial(client, summary, v1, changes, operator_capacities, site_index, calendar)
        downtime_1 = register_colliding_downtime(client, summary, v1, v2, changes, clock(), site_index, calendar)
        v3 = replan_with_chassis(client, summary, v2, changes, downtime_1, FAST_TIER, operator_capacities, site_index)
        v3_merged_groups = site_index.merged_external_groups(changes.urgent)
        readout = reconcile_readouts(client, summary, [v1, v2, v3], v3_merged_groups, site_index, changes)
        closure = run_post_adoption_closure(
            client, summary, clock, site_index, calendar, v3, changes, downtime_1, FAST_TIER
        )
    reconcile_ledger(
        summary,
        database,
        built["counts"],
        seed,
        [v1, v2, v3],
        changes,
        [downtime_1, closure["withdrawal"]["downtime_2"]],
        v3_merged_groups,
        readout,
        closure,
    )
