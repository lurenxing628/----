"""Stage C4 post-adoption closure: outsourcing dispatch (C4.1), reports/analytics/calibration (C4.2),
and Downtime #2 + batch withdrawal 1->0 isolation across reports, dashboard, actual Gantt and next preflight (C4.3/C4.4)."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from datetime import time as day_time
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Sequence, Set, Tuple
from urllib.parse import urlencode

from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_http import BASE, SampleClient

from .facts import FieldChanges
from .field_changes import DECLARED, create_downtime
from .invariants import row_spans
from .replan import check_downtime_surfaces, fetch_report_rows
from .report import Summary
from .scheduling import preflight
from .site import FactoryClock
from .site_targets import ShiftCalendar, SiteIndex, withdraw_downtime_target


def _resource_operation_counts(tasks: Sequence[Mapping[str, Any]]) -> Dict[Tuple[str, str], int]:
    ops: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for row in tasks:
        for span in row_spans(row):
            if span.end <= span.start:
                continue
            for kind, ref in (("machine", span.machine_ref), ("operator", span.operator_ref)):
                if ref is not None:
                    ops[kind, ref].add(row["operation_ref"])
    return {key: len(op_refs) for key, op_refs in ops.items()}


def _dispatch_outsourcing(
    client: SampleClient,
    summary: Summary,
    clock: FactoryClock,
    site_index: SiteIndex,
    v3: Mapping[str, Any],
    changes: FieldChanges,
) -> Dict[str, Any]:
    """C4.1: dispatch one eligible first-operation standalone external task (in_transit) through public HTTP routes."""
    reported_batches = {fact.batch_id for fact in changes.facts}
    v3_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in v3["document"]["data"]["tasks"]:
        v3_by_batch[row["batch_id"]].append(row)
    ready_batches = {
        row["business_code"]
        for row in site_index.seed["blueprint"]["batches"]
        if row["fields"]["ready_status"] == "yes"
    }
    chosen: Dict[str, Any] = {}
    for batch_id in sorted(ready_batches):
        if batch_id in reported_batches:
            continue
        first_op = min(v3_by_batch[batch_id], key=lambda row: row["sequence"])
        if first_op["source"] == "external" and first_op["supplier_ref"] is not None:
            chosen = {
                "batch_id": batch_id,
                "batch_ref": site_index.batch_refs[batch_id],
                "operation_ref": first_op["operation_ref"],
                "supplier_ref": first_op["supplier_ref"],
                "sequence": first_op["sequence"],
            }
            break
    require(bool(chosen), "v3 找不到可发出登记的已齐套首道外协工序。")

    with summary.step("C4.1", "外协首道发出登记（targets→preview→confirm→receipts）") as facts:
        targets = client.get(
            BASE + "/outsourcing/targets?" + urlencode({"batch_ref": chosen["batch_ref"], "size": 50})
        )["items"]
        target_row = next(
            (item for item in targets if item["operation_ref"] == chosen["operation_ref"]),
            None,
        )
        require(
            target_row is not None and target_row["can_register"] is True and target_row["outsourcing_ref"] is None,
            f"目标外协工序不可发出登记：{chosen['batch_id']}#{chosen['sequence']} -> {target_row}",
        )
        sent = clock().replace(microsecond=0)
        planned = sent + timedelta(days=2)
        payload = {
            "declared_operator": DECLARED,
            "target": {
                "kind": "single",
                "batch_ref": chosen["batch_ref"],
                "supplier_ref": chosen["supplier_ref"],
                "operation_refs": [chosen["operation_ref"]],
            },
            "confirmedState": "in_transit",
            "sent": sent.isoformat(),
            "planned": planned.isoformat(),
            "reason": "[动态现场闭环] 首道外协发出登记",
        }
        preview = client.post(BASE + "/outsourcing/receipts/preview", {"input": payload})["data"]
        require(preview["can_confirm"] is True, f"外协发出预览不允许提交：{preview}")
        receipt = client.command_preview(BASE + "/outsourcing/receipts", preview["preview_ref"])
        require(
            receipt["result"] == "committed" and receipt["data"]["confirmedState"] == "in_transit",
            f"外协发出没有提交为 in_transit：{receipt}",
        )
        outsourcing_ref = receipt["data"]["outsourcing_ref"]
        listed = client.get(
            BASE + "/outsourcing/receipts?" + urlencode({"batch_ref": chosen["batch_ref"], "size": 50})
        )["items"]
        found = next((item for item in listed if item["outsourcing_ref"] == outsourcing_ref), None)
        require(
            found is not None
            and found["confirmedState"] == "in_transit"
            and found["target"]["batch_ref"] == chosen["batch_ref"]
            and found["target"]["supplier_ref"] == chosen["supplier_ref"]
            and found["target"]["operation_refs"] == [chosen["operation_ref"]],
            f"外协收发目录未回读到刚发出的记录：{outsourcing_ref} / {listed}",
        )
        facts.append(f"{chosen['batch_id']}#{chosen['sequence']} in_transit")
        facts.append(f"登记单 {outsourcing_ref[:8]}")
    return {
        **chosen,
        "outsourcing_ref": outsourcing_ref,
        "sent": sent.isoformat(),
        "planned": planned.isoformat(),
    }


def _verify_reports_and_calibration(
    client: SampleClient,
    summary: Summary,
    v3: Mapping[str, Any],
    changes: FieldChanges,
    site_index: SiteIndex,
    downtime_1: Mapping[str, Any],
) -> Dict[Tuple[str, str], int]:
    """C4.2: reconcile /reports/{overdue,utilization,downtime}, /analytics?topic=records and /calibration."""
    v3_tasks = v3["document"]["data"]["tasks"]
    with summary.step("C4.2", "报表 / 复盘记录 / 校准样本对账") as facts:
        # 1. /reports/overdue：按真实交付事实核集合（不硬断言非空）
        overdue_rows = fetch_report_rows(client, "overdue")
        due_by_batch = {
            row["business_code"]: row["fields"]["due_date"] for row in site_index.seed["blueprint"]["batches"]
        }
        due_by_batch[changes.urgent["business_code"]] = changes.urgent["due_date"]
        max_end_by_batch: Dict[str, datetime] = {}
        for row in v3_tasks:
            end_dt = datetime.fromisoformat(row["end"])
            b_id = row["batch_id"]
            if b_id not in max_end_by_batch or end_dt > max_end_by_batch[b_id]:
                max_end_by_batch[b_id] = end_dt
        expected_overdue = {
            b_id
            for b_id, end_dt in max_end_by_batch.items()
            if end_dt >= datetime.combine(date.fromisoformat(due_by_batch[b_id]) + timedelta(days=1), day_time(0))
        }
        actual_overdue = {row["batch_label"] for row in overdue_rows}
        require(
            actual_overdue == expected_overdue,
            f"/reports/overdue 与 v3 真实交期事实不一致：实际 {actual_overdue} != 应 {expected_overdue}",
        )

        # 2. /reports/utilization：跨页 70 资源，核去重工序数
        util_rows = fetch_report_rows(client, "utilization")
        expected_util = _resource_operation_counts(v3_tasks)
        util_counts: Dict[Tuple[str, str], int] = {}
        for row in util_rows:
            key = (row["resource_kind"], row["resource_ref"])
            require(key not in util_counts, f"/reports/utilization 出现重复资源：{key}")
            util_counts[key] = row["task_count"]
        require(
            util_counts == expected_util,
            f"/reports/utilization 70 资源任务数与 v3 实占段不一致：资源 {len(util_counts)}/{len(expected_util)}",
        )

        # 3. /reports/downtime：核 5 条有效停机（4 蓝图 + 停机 #1）无冲突
        dt_rows = fetch_report_rows(client, "downtime")
        expected_dt_count: Dict[str, int] = defaultdict(int)
        for m_ref, spans in site_index.blueprint_downtimes.items():
            expected_dt_count[m_ref] += len(spans)
        expected_dt_count[downtime_1["machine_ref"]] += 1
        actual_dt_by_machine = {row["resource_ref"]: row for row in dt_rows}
        require(
            set(actual_dt_by_machine) == set(expected_dt_count)
            and all(
                actual_dt_by_machine[m_ref]["downtime_count"] == count
                and actual_dt_by_machine[m_ref]["schedule_overlap_count"] == 0
                and actual_dt_by_machine[m_ref]["schedule_overlap_hours"] == 0
                for m_ref, count in expected_dt_count.items()
            ),
            f"/reports/downtime 与 5 条有效停机无冲突事实不一致：{dt_rows}",
        )

        # 4. /analytics?topic=records：核 5 条报工（含第 5 笔开放尾单）与精确工时
        records_doc = client.get(BASE + "/analytics?" + urlencode({"topic": "records", "size": 50}))
        record_rows = records_doc["rows"]
        require(
            records_doc["page"]["total"] == len(record_rows) == len(changes.facts) == 5,
            f"/analytics?topic=records 报工条数不是 5：{records_doc['page']}",
        )
        actual_records = {
            row["report_ref"]: (
                row["operation_ref"],
                row["completed_quantity"],
                None if row["effective_processing_hours"] is None else Decimal(str(row["effective_processing_hours"])),
                row["actual_end"],
            )
            for row in record_rows
        }
        expected_records = {
            fact.report_ref: (
                fact.operation_ref,
                fact.quantity,
                fact.effective_hours,
                None if fact.actual_end is None else fact.actual_end.isoformat(),
            )
            for fact in changes.facts
        }
        require(
            actual_records == expected_records,
            f"/analytics?topic=records 明细与 5 笔报工不一致：{actual_records} != {expected_records}",
        )
        open_tail = changes.open_tail_fact
        open_tail_row = next(row for row in record_rows if row["report_ref"] == open_tail.report_ref)
        require(
            open_tail_row["actual_end"] is None and open_tail_row["event_time"] == open_tail.actual_start.isoformat(),
            f"/analytics?topic=records 开放尾单时间口径不符：{open_tail_row}",
        )

        # 5. /calibration?status=has_samples：核 1.99 / 1.19 两条有效完工样本及详情
        cal_query = {"status": "has_samples", "size": 50}
        cal_doc = client.document(BASE + "/calibration?" + urlencode(cal_query))
        cal_as_of = cal_doc["meta"]["as_of"]
        cal_stamp = cal_doc["meta"]["source_stamp"]
        cal_items = cal_doc["data"]["items"]
        expected_cal_facts = {
            fact.report_ref: fact for fact in changes.facts if fact.kind in ("complete", "other_machine")
        }
        require(
            len(cal_items) == len(expected_cal_facts) == 2,
            f"/calibration?status=has_samples 有效样本条目数不是 2：{len(cal_items)}",
        )
        matched_reports: Set[str] = set()
        for item in cal_items:
            require(
                item["eligible_sample_count"] == 1
                and item["status"] == "insufficient_data"
                and any(reason["code"] == "insufficient_samples" for reason in item["blocked_reasons"]),
                f"校准条目状态或样本数不符：{item}",
            )
            detail = client.get(
                BASE
                + "/calibration/"
                + item["suggestion_ref"]
                + "?"
                + urlencode({**cal_query, "as_of": cal_as_of, "source_stamp": cal_stamp})
            )
            eligible_samples = [sample for sample in detail["samples"] if sample["eligible"] is True]
            require(len(eligible_samples) == 1, f"校准详情有效样本数不是 1：{detail['samples']}")
            sample = eligible_samples[0]
            require(len(sample["report_refs"]) == 1, f"校准样本关联报工数不是 1：{sample}")
            rep_ref = sample["report_refs"][0]
            require(rep_ref in expected_cal_facts, f"校准样本指向预期外报工：{rep_ref}")
            fact = expected_cal_facts[rep_ref]
            require(
                Decimal(str(sample["effective_processing_hours"])) == fact.effective_hours
                and sample["completed_quantity"] == fact.quantity,
                f"校准样本有效工时/数量与报工不一致：{sample} != {fact}",
            )
            matched_reports.add(rep_ref)
        require(matched_reports == set(expected_cal_facts), f"校准详情未覆盖两条完工报工：{matched_reports}")

        facts.append(f"超期{len(overdue_rows)} 利用率{len(util_counts)}资源 停机0冲突")
        facts.append(
            "复盘报工5条 校准有效样本2（{}h/{}h）".format(
                changes.fact("complete").effective_hours, changes.fact("other_machine").effective_hours
            )
        )
    return util_counts


def _downtime_and_withdraw(
    client: SampleClient,
    summary: Summary,
    clock: FactoryClock,
    site_index: SiteIndex,
    calendar: ShiftCalendar,
    v3: Mapping[str, Any],
    changes: FieldChanges,
    downtime_1: Mapping[str, Any],
    outsourcing: Mapping[str, Any],
    before_util_counts: Mapping[Tuple[str, str], int],
    tier: str,
) -> Dict[str, Any]:
    """C4.3 & C4.4: register Downtime #2 on an untouched v3 batch (hit 1), withdraw it, and prove 1->0 across
    downtime report, dashboard, utilization, actual Gantt and next preflight chassis."""
    v3_plan_ref = v3["plan"]["plan_ref"]
    v3_tasks = v3["document"]["data"]["tasks"]
    excluded = {fact.batch_id for fact in changes.facts} | {outsourcing["batch_id"]}

    with summary.step("C4.3", "登记必撞停机 #2 + 撤出前冲突/实绩面采证") as facts:
        target = withdraw_downtime_target(calendar, site_index, v3_tasks, clock(), excluded, [downtime_1])
        batch_id = target["batch_id"]
        control_id = target["control_batch_id"]
        batch_ref = (
            changes.urgent["batch_ref"]
            if batch_id == changes.urgent["business_code"]
            else site_index.batch_refs[batch_id]
        )
        target_tasks = [row for row in v3_tasks if row["batch_id"] == batch_id]
        control_tasks = [row for row in v3_tasks if row["batch_id"] == control_id]
        target_internal_count = sum(1 for row in target_tasks if row["source"] == "internal")
        target_resource_delta = _resource_operation_counts(target_tasks)
        downtime_2 = create_downtime(client, target, reason_detail="[动态现场闭环] 必撞停机2：验证撤批隔离")
        before_dt_row, before_dash_dt = check_downtime_surfaces(client, downtime_2, expect_hit=True)
        require(
            before_dt_row["schedule_overlap_count"] == 1 and before_dash_dt["known_risk_count"] == 1,
            f"停机 #2 撤出前冲突数不是 1：报表={before_dt_row['schedule_overlap_count']} 值班台={before_dash_dt['known_risk_count']}",
        )
        before_delivery = client.get(BASE + "/dashboard?" + urlencode({"category": "delivery", "size": 100}))[
            "categories"
        ]["delivery"]
        require(before_delivery["assessed_count"] == 94, f"撤出前值班台交期评估批次数不是 94：{before_delivery}")
        before_gantt = client.post(
            BASE + "/actual-gantt", {"plan_ref": v3_plan_ref, "batch_ids": [batch_id, control_id]}
        )["data"]
        before_target_gantt = sum(1 for item in before_gantt["items"] if item["task"]["batch_id"] == batch_id)
        before_ctrl_gantt = sum(1 for item in before_gantt["items"] if item["task"]["batch_id"] == control_id)
        require(
            before_target_gantt == len(target_tasks) > 0 and before_ctrl_gantt == len(control_tasks) > 0,
            f"撤出前实际甘特任务数不符：目标 {before_target_gantt}/{len(target_tasks)} 对照 {before_ctrl_gantt}/{len(control_tasks)}",
        )
        facts.append(
            "{}#{} {:%m-%d %H:%M}~{:%H:%M}".format(batch_id, target["sequence"], downtime_2["start"], downtime_2["end"])
        )
        facts.append(f"撤前冲突1 交期评估94 甘特目标{before_target_gantt}/对照{before_ctrl_gantt}")

    with summary.step("C4.4", "撤出批次 + 多表面 1→0 与底盘扣减核验") as facts:
        detail = client.get(BASE + "/entities/batch/" + batch_ref)
        require(
            detail["capabilities"]["batch.withdraw"] is True,
            f"批次 {batch_id} 不允许撤出：{detail['blocked_reasons']}",
        )
        receipt = client.command_plain(
            BASE + "/entities/batch/" + batch_ref + "/withdraw",
            {
                "expected_batch_revision": detail["revision"],
                "expected_plan_version": detail["plan_membership"]["version"],
                "declared_operator": DECLARED,
                "reason": "[动态现场闭环] 撤出批次验证停机冲突隔离",
            },
        )
        require(receipt["result"] == "committed", f"撤出批次未提交：{receipt}")

        # 1. 停机报表 & 值班台停机：1 -> 0，且已评估工序精确扣减该批自制工序数
        _, after_dash_dt = check_downtime_surfaces(client, downtime_2, expect_hit=False)
        require(
            after_dash_dt["assessed_count"] == before_dash_dt["assessed_count"] - target_internal_count,
            "撤出后值班台停机已评估工序扣减不符：{} -> {} (应减 {})".format(
                before_dash_dt["assessed_count"], after_dash_dt["assessed_count"], target_internal_count
            ),
        )

        # 2. 值班台交期：94 -> 93
        after_delivery = client.get(BASE + "/dashboard?" + urlencode({"category": "delivery", "size": 100}))[
            "categories"
        ]["delivery"]
        require(after_delivery["assessed_count"] == 93, f"撤出后值班台交期评估批次数不是 93：{after_delivery}")

        # 3. 利用率：70 资源仍在，逐资源任务关联数精确扣减该批自制工序的设备+人员占用
        after_util_rows = fetch_report_rows(client, "utilization")
        after_util_counts = {(row["resource_kind"], row["resource_ref"]): row["task_count"] for row in after_util_rows}
        expected_after_util = {
            key: before_util_counts[key] - target_resource_delta.get(key, 0)
            for key in before_util_counts
            if before_util_counts[key] - target_resource_delta.get(key, 0) > 0
        }
        require(
            after_util_counts == expected_after_util,
            f"撤出后利用率各资源任务关联扣减不精确：合计 {sum(before_util_counts.values())} -> {sum(after_util_counts.values())} (应减 {sum(target_resource_delta.values())})",
        )

        # 4. 实际甘特：目标批清零，对照批保留
        after_gantt = client.post(
            BASE + "/actual-gantt", {"plan_ref": v3_plan_ref, "batch_ids": [batch_id, control_id]}
        )["data"]
        after_target_gantt = sum(1 for item in after_gantt["items"] if item["task"]["batch_id"] == batch_id)
        after_ctrl_gantt = sum(1 for item in after_gantt["items"] if item["task"]["batch_id"] == control_id)
        require(
            after_target_gantt == 0 and after_ctrl_gantt == before_ctrl_gantt,
            f"撤出后实际甘特剔除异常：目标 {after_target_gantt} 对照 {after_ctrl_gantt}/{before_ctrl_gantt}",
        )

        # 5. 新一轮预检：底盘自动带入剩余 93 批（868 - 该批工序数）
        remembered = client.get(BASE + "/scheduling/preferences")["input"]
        next_checked = preflight(client, dict(remembered, batch_refs=[], search_depth_tier=tier))
        expected_remaining_ops = len(v3_tasks) - len(target_tasks)
        require(
            next_checked["counts"]["selected_batches"] == 93
            and next_checked["counts"]["selected_tasks"] == expected_remaining_ops
            and batch_ref not in next_checked["chassis_batch_refs"],
            f"撤出后新一轮预检底盘不符：{next_checked['counts']}",
        )
        facts.append(f"撤批 {batch_id} 停机冲突1→0 交期94→93")
        facts.append(f"利用率任务关联扣{sum(target_resource_delta.values())} 底盘93批/{expected_remaining_ops}工序")
    return {
        "downtime_2": downtime_2,
        "batch_ref": batch_ref,
        "batch_id": batch_id,
    }


def run_post_adoption_closure(
    client: SampleClient,
    summary: Summary,
    clock: FactoryClock,
    site_index: SiteIndex,
    calendar: ShiftCalendar,
    v3: Mapping[str, Any],
    changes: FieldChanges,
    downtime_1: Mapping[str, Any],
    tier: str,
) -> Dict[str, Any]:
    """Run C4.1 -> C4.2 -> C4.3 -> C4.4 after C3 readouts and return closure facts for ``ledger.py``."""
    outsourcing = _dispatch_outsourcing(client, summary, clock, site_index, v3, changes)
    before_util_counts = _verify_reports_and_calibration(client, summary, v3, changes, site_index, downtime_1)
    withdrawal = _downtime_and_withdraw(
        client,
        summary,
        clock,
        site_index,
        calendar,
        v3,
        changes,
        downtime_1,
        outsourcing,
        before_util_counts,
        tier,
    )
    return {
        "outsourcing": outsourcing,
        "withdrawal": withdrawal,
    }
