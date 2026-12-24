"""The probe's three stages in order: A static build and check, B first adoption v1, C field changes, trial v2,
re-scheduling v3 and the four-way reconciliation; every step goes through the public HTTP contracts."""

from datetime import date, datetime
from datetime import time as day_time
from pathlib import Path
from typing import Any, Dict, Mapping

from tools.wufenchang_demo.builder import build_database
from web.bootstrap.sample_constraint_checks import check_candidate, require
from web.bootstrap.sample_http import BASE, SampleClient

from .field_changes import apply_field_changes
from .invariants import plan_invariants
from .ledger import reconcile_ledger
from .readouts import reconcile_readouts
from .replan import replan_with_chassis
from .report import Summary
from .scheduling import adopt_candidate, formal_plan, preflight, recommended, solve
from .site import FactoryClock, served_site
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
) -> Dict[str, Any]:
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
        plan = adopt_candidate(client, chosen["candidate_ref"], "动态现场闭环：首版正式采用")
        require(plan["version"] == 1, f"首版采用的正式版本不是 v1：{plan}")
        document = formal_plan(client, plan["plan_ref"], candidate["tasks"])
        verdict = plan_invariants(document["data"]["tasks"], operator_capacities=operator_capacities)
        facts.append("v1 工序{}".format(document["data"]["task_count"]))
        facts.append(
            "设备/人员超容0（人员并发峰值{}）前后道倒挂0（{}对）合并外协同窗{}组".format(
                checks["peak_operator_concurrency"], checks["precedence_checks"], checks["merged_external_cycles"]
            )
        )
        facts.append("分段复核{}段".format(verdict["segments"]))
    return {"run": run, "candidate": chosen, "plan": plan, "document": document}


def run_probe(work_dir: Path, start: date, summary: Summary) -> None:
    """Run stages A, B and C against a database built in ``work_dir``; any failed step or invariant raises. The build
    moves a weekend ``start`` to the next Monday; the window it wrote is the one start date every later stage uses."""
    database = work_dir / "db" / "aps.db"
    built = build_stage(summary, database, start, work_dir)
    seed = built["seed"]
    operator_capacities = _operator_capacities(seed)
    effective_start = date.fromisoformat(seed["schedule_window"]["start_date"])
    clock = FactoryClock(datetime.combine(effective_start, FIRST_RUN_TIME))
    with served_site(database, work_dir, clock) as client:
        checked = check_stage(client, summary)
        v1 = first_adoption(client, summary, seed, checked, operator_capacities)
        changes = apply_field_changes(client, summary, clock, effective_start, v1)
        v2 = adopt_trial(client, summary, v1, changes, operator_capacities)
        v3 = replan_with_chassis(client, summary, v2, changes, FAST_TIER, operator_capacities)
        reconcile_readouts(client, summary, [v1, v2, v3], database)
    reconcile_ledger(summary, database, built["counts"], seed["blueprint"], [v1, v2, v3], changes)
