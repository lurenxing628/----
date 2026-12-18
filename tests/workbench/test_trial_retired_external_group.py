"""建稿前已删除或撤出的外协批次：原外协分组从这一版正式计划的发布来源归档恢复，不按当前活表核对。

B1 有一道自制工序和一道分组外协工序（外协组 EG），B2 一道自制工序；第 1 版由候选采用发布。之后 B1 从当前正式版撤出，
或撤出后删除（冻结的外协周期记录随批次级联删除）：从这一版建稿时 B1 只读列出、不参与本次试调，它那道外协工序的原分组取
发布来源归档里的（候选的运行归档，或采用的试调方案的草稿行），整稿不因找不到现场外协记录报 trial_base_incomplete；
调整 B2 后照常保存、核对并正式采用，新正式版只写 B2。撤出与删除都走公开批次命令。
"""

import json
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.process_commands_support import op_ref as template_op_ref
from tests.workbench.process_commands_support import source_input
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import (
    batch_command,
    changed,
    create,
    process_command,
    read_draft,
    record_template_births,
    revise_template_hours,
    service,
    settle_part_template,
    sync_operations,
    written_draft,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case


def _external_b1(case):
    """给 B1 补一道分组外协工序（P1 第 2 道，外协组 EG，周期 2 天）和一批只有自制工序的 B2；返回 B2 的工序编号。"""
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="P1", start_seq=2, end_seq=2,
               merge_mode="separate", total_us=None, supplier_id="S1"))
    insert_row(case.conn, "PartOperations", dict(part_no="P1", seq=2, op_type_id="EXT", op_type_name="Heat treatment",
               source="external", supplier_id="S1", ext_group_id="EG", ext_us=2 * DAY_US, setup_us=None, unit_us=None,
               status="active"))
    case.operation(seq=2, op_type_id="EXT", op_type_name="Heat treatment", source="external", supplier_id="S1",
                   machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US)
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    return b2


def _official_v1(case):
    accepted = case.accept(key="retired-external-run-v1", settings=case.settings("B1", "B2"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run is not None and run["state"] == "complete", run
    candidate_ref = run["candidates"][0]["candidate_ref"]
    adopter = candidate_adoption_service(case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    outcome = adopter.adopt(candidate_ref, checked["write_context"]["write_token"], "retired-external-adopt-v1", INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _retire_b1(case, mode):
    """经公开批次命令把 B1 从当前正式版撤出；``deleted`` 撤出后再删除。"""
    withdraw_batch(case.conn, "B1")
    if mode == "deleted":
        delete_batch(case.conn, "B1")


def _stored_external_groups(case, draft_ref):
    """草稿落库行（``original_json``）里外协工序记下的原外协分组号，按行序。"""
    originals = [json.loads(text) for (text,) in case.conn.execute(
        "SELECT original_json FROM WorkbenchTrialRows WHERE draft_ref=? ORDER BY ordinal", (draft_ref,))]
    return [(original["batch"]["batch_id"], original["external_group"]["group_id"])
            for original in originals if original["operation"]["source"] == "external"]


def _adjust_and_adopt(case, plan, key, start):
    """从 ``plan`` 建稿，确认 B1 两道工序都只读、外协那道保持原周期并在落库草稿行里记下原分组 EG，把 B2 挪到
    ``start``，保存并正式采用。"""
    draft = create(case, {"base": {"plan_ref": plan["plan_ref"]}}, key=key + "-create")
    assert _stored_external_groups(case, draft["draft_ref"]) == [("B1", "EG")]
    assert draft["validation"]["issues"] == [], draft["validation"]
    b1_tasks = [task for task in draft["tasks"] if task["batch_id"] == "B1"]
    assert [task["source"] for task in b1_tasks] == ["internal", "external"]
    assert all(task["edit_context"]["can_change"] is False for task in b1_tasks)
    external = b1_tasks[1]
    assert (external["original"]["start"], external["original"]["end"]) == (external["start"], external["end"])
    movable = next(index for index, task in enumerate(draft["tasks"]) if task["batch_id"] == "B2")
    moved = changed(case, draft, task=movable, start=start, machine="M2", operator="O2", key=key + "-change")
    assert moved["validation"]["issues"] == [], moved["validation"]
    saved = service(case.conn).save(draft["draft_ref"], {"name": key}, moved["write_context"]["write_token"],
                                    key + "-save")["data"]
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], key + "-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]


def _schedule(case, version):
    return [tuple(row) for row in case.conn.execute(
        "SELECT op_id,start_time FROM Schedule WHERE version=? ORDER BY id", (version,))]


@pytest.mark.parametrize("mode", ["deleted", "withdrawn"])
def test_external_group_of_a_batch_retired_before_the_draft_comes_from_the_candidate_archive(trial_case, mode):
    """第 1 版由候选采用发布：B1 删除或撤出后从第 1 版建稿，B1 的外协原分组取候选的运行归档，B2 照常调整并采用。"""
    case = trial_case
    b2 = _external_b1(case)
    v1 = _official_v1(case)
    _retire_b1(case, mode)
    v2 = _adjust_and_adopt(case, v1, "retired-external-" + mode, "2026-09-09T13:00:00")
    assert _schedule(case, v2["version"]) == [(b2, "2026-09-09T13:00:00")]


def test_external_group_of_a_batch_deleted_before_the_draft_comes_from_the_adopted_scenario(trial_case):
    """第 2 版由试调方案采用发布（B1 仍在）：之后删除 B1 再从第 2 版建稿，B1 的外协原分组取那份方案草稿行里记下的，
    B2 照常调整并采用。"""
    case = trial_case
    b2 = _external_b1(case)
    v1 = _official_v1(case)
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="scenario-external-v2-create")
    movable = next(index for index, task in enumerate(draft["tasks"]) if task["batch_id"] == "B2")
    moved = changed(case, draft, task=movable, start="2026-09-09T13:00:00", machine="M2", operator="O2",
                    key="scenario-external-v2-change")
    saved = service(case.conn).save(moved["draft_ref"], {"name": "Scenario v2"}, moved["write_context"]["write_token"],
                                    "scenario-external-v2-save")["data"]
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    v2 = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "scenario-external-v2-adopt",
                       INTENT)["data"]["official_plan"]
    _retire_b1(case, "deleted")
    v3 = _adjust_and_adopt(case, v2, "scenario-external-deleted", "2026-09-09T14:00:00")
    assert _schedule(case, v3["version"]) == [(b2, "2026-09-09T14:00:00")]


def _merged_group_candidate(case, key="r6-a3"):
    """P1：第 1 道车削 3h，第 2~4 道合并外协组 G（1 天），第 5 道车削 1h；排产返回 (candidate_ref, ops)。"""
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
        "VALUES ('G','P1',2,4,'merged',86400000000,'S1')"
    )
    for seq, unit_us in ((1, HOUR_US), (5, HOUR_US // 3)):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',?,'T1','Turning','internal',0,?)", (seq, unit_us),
        )
    for seq in (2, 3, 4):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,"
            "ext_group_id,setup_us,unit_us) VALUES ('P1',?,'T1','Turning','external','S1','G',0,0)", (seq,),
        )
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    ops = tuple(sync_operations(case, "B1", f"{key}-sync-000001"))
    accepted = case.accept(key=f"{key}-run-000001", settings=case.settings("B1", start_date="2026-09-09"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run is not None and run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"], ops


def _merged_group_route(case):
    ref, ops = _merged_group_candidate(case)
    adopter = candidate_adoption_service(case.conn)
    checked = adopter.preview(ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(ref, checked["write_context"]["write_token"], "r6-a3-adopt-00001", INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]["version"], ops


def _task(data, seq):
    return next(task for task in data["tasks"] if task["batch_id"] == "B1" and task["sequence"] == seq)


def _move(case, draft, seq, start, *, cascade, key):
    task = _task(draft, seq)
    payload = {
        "task_ref": task["task_ref"],
        "machine_ref": task["machine_ref"],
        "operator_ref": task["operator_ref"],
        "start": start,
        "cascade_downstream": cascade,
    }
    svc = service(case.conn)
    return written_draft(svc, svc.change(draft["draft_ref"], payload, draft["write_context"]["write_token"], key))


def test_split_merged_group_cascade_preserves_upstream_group_bound_symmetrically(trial_case):
    """R6-A3(1)：先单拖第 2 道至 11–12 日，再勾顺延拖第 4 道至 10–11 日，组外第 5 道推至 12 日 08:00 后且 0 前序冲突，
    且与先拖第 4 道再勾顺延拖第 2 道完全对称。"""
    case = trial_case
    version, _ops = _merged_group_route(case)

    def _run(tag, first_seq, second_seq):
        draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key=f"r6a3-split-draft-{tag}")
        # 先将第 5 道放到 11 日 12:00（晚于 11 日 08:00、早于 12 日 08:00），确保仅靠 11 日 08:00 推不动它。
        staged = _move(case, draft, 5, "2026-09-11T12:00:00", cascade=False, key=f"r6a3-split-s5-{tag}")
        step1 = _move(case, staged, first_seq, "2026-09-11T08:00:00", cascade=False, key=f"r6a3-split-1-{tag}")
        return _move(case, step1, second_seq, "2026-09-10T08:00:00", cascade=True, key=f"r6a3-split-2-{tag}")

    drag_2_then_4 = _run("2-4", 2, 4)
    drag_4_then_2 = _run("4-2", 4, 2)
    for data in (drag_2_then_4, drag_4_then_2):
        op5 = _task(data, 5)
        assert op5["start"] >= "2026-09-12T08:00:00", op5
        codes = [item["code"] for item in data["validation"]["issues"]]
        assert "precedence_violation" not in codes, data["validation"]
        assert "external_group_split" in codes, data["validation"]
    assert (_task(drag_2_then_4, 5)["start"], _task(drag_2_then_4, 5)["end"]) == (
        _task(drag_4_then_2, 5)["start"], _task(drag_4_then_2, 5)["end"],
    )


def test_merged_group_rejoin_skips_protected_member_at_target_and_blocks_past_actual_start(trial_case):
    """R6-A3(2)：第 4 道已报工且已在目标周期时，组外第 1 道勾顺延推动第 2–4 道重聚，第 2/3 道成功对齐、第 4 道不触发
    422 cascade_blocked 且不产生伪变更记录；反向当第 1 道推过第 4 道实际首开时仍返回 422 cascade_blocked。"""
    case = trial_case
    version, ops = _merged_group_route(case)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="r6a3-rejoin-draft-01")
    assert _move(case, draft, 4, "2026-09-10T08:00:00", cascade=False, key="r6a3-rejoin-split-01")["revision"] == 2

    reported = case.command(
        "create",
        case.task(version, ops[3]),
        case.external_values(1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T10:00:00"),
    )
    assert reported["result"] == "committed", reported
    reread = read_draft(case.conn, draft["draft_ref"])
    assert _task(reread, 4)["edit_context"]["can_change"] is False
    assert _task(reread, 2)["edit_context"]["can_change"] is True

    rejoined = _move(case, reread, 1, "2026-09-09T09:00:00", cascade=True, key="r6a3-rejoin-ok-01")
    for seq in (2, 3, 4):
        assert (_task(rejoined, seq)["start"], _task(rejoined, seq)["end"]) == (
            "2026-09-10T08:00:00", "2026-09-11T08:00:00",
        )
    assert _task(rejoined, 5)["start"] >= "2026-09-11T08:00:00"
    assert not any(
        item["code"] in ("external_group_split", "precedence_violation")
        for item in rejoined["validation"]["issues"]
    ), rejoined["validation"]
    cascaded_refs = [item["task_ref"] for item in rejoined["change_history"][-1]["cascaded"]]
    assert _task(rejoined, 2)["task_ref"] in cascaded_refs
    assert _task(rejoined, 3)["task_ref"] in cascaded_refs
    assert _task(rejoined, 4)["task_ref"] not in cascaded_refs

    rev_before = case.conn.execute(
        "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
    ).fetchone()[0]
    with pytest.raises(WorkbenchCommandRejected) as exc:
        _move(case, rejoined, 1, "2026-09-10T08:00:00", cascade=True, key="r6a3-rejoin-blk-01")
    assert (exc.value.code, exc.value.status) == ("cascade_blocked", 422)
    assert case.conn.execute(
        "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
    ).fetchone()[0] == rev_before


def test_chained_merged_external_groups_validate_cleanly(trial_case):
    """链式相邻合并外协组（2/3/4 组）建稿与重读均通过拓扑核对且无误报。"""
    case = trial_case
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.commit()

    for group_count in (2, 3, 4):
        part_no = f"P_CH{group_count}"
        batch_id = f"B_CH{group_count}"
        case.conn.execute("INSERT INTO Parts(part_no,part_name,route_parsed) VALUES (?,'Chain','yes')", (part_no,))
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES (?,1,'T1','Turning','internal',0,3600000000)", (part_no,),
        )
        seq = 2
        for g in range(1, group_count + 1):
            gid = f"G{group_count}_{g}"
            case.conn.execute(
                "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                "VALUES (?,?,?,?,'merged',86400000000,'S1')", (gid, part_no, seq, seq + 1),
            )
            for s in (seq, seq + 1):
                case.conn.execute(
                    "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,"
                    "ext_group_id,setup_us,unit_us) VALUES (?,?,'T1','Turning','external','S1',?,0,0)",
                    (part_no, s, gid),
                )
            seq += 2
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES (?,?,'T1','Turning','internal',0,3600000000)", (part_no, seq),
        )
        case.batch(batch_id, part_no=part_no, quantity=1)
        case.conn.commit()
        settle_part_template(case.conn, part_no=part_no)
        sync_operations(case, batch_id, f"r6-chain-sync-000{group_count}")
        accepted = case.accept(
            key=f"r6-chain-run-0000{group_count}", settings=case.settings(batch_id, start_date="2026-09-09")
        )
        run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        assert run is not None and run["state"] == "complete", run
        draft = create(
            case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key=f"r6-chain-draft-00{group_count}"
        )
        fetched = read_draft(case.conn, draft["draft_ref"])
        assert fetched["validation"]["constraints_status"] == "valid", fetched["validation"]
        assert fetched["validation"]["issues"] == [], fetched["validation"]
        assert len(fetched["tasks"]) == 2 * group_count + 2


def test_cascade_skips_operation_whose_identity_changed_after_draft_creation(trial_case):
    """R6-A4 顺延协同：建稿后中间第 2 道被工艺同步替换导致身份失效，勾顺延拖动第 1 道时跳过失效第 2 道、顺延第 3 道，
    不误报 422 cascade_blocked，且第 3 道报 predecessor_inactive。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    for seq in (1, 2, 3):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',?,'T1','Turning','internal',0,3600000000)", (seq,),
        )
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    accepted = case.accept(key="r6a4-casc-run-01", settings=case.settings("B1", start_date="2026-09-09"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run is not None and run["state"] == "complete", run
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="r6a4-casc-draft-01")

    revise_template_hours(case.conn, "r6a4-casc-rev-01", {2: {"unit_hours": 0.5}})
    sync_operations(case, "B1", "r6a4-casc-sync-01")

    moved = _move(case, draft, 1, "2026-09-09T12:00:00", cascade=True, key="r6a4-casc-chg-01")
    assert _task(moved, 1)["start"] == "2026-09-09T12:00:00"
    assert _task(moved, 3)["start"] == "2026-09-09T13:00:00"
    assert [item["task_ref"] for item in moved["change_history"][-1]["cascaded"]] == [_task(moved, 3)["task_ref"]]
    inactive = [i for i in moved["validation"]["issues"] if i["code"] == "predecessor_inactive"]
    assert [(i["task_ref"], i["related_task_ref"]) for i in inactive] == [
        (_task(moved, 3)["task_ref"], _task(moved, 2)["task_ref"])
    ]
    assert not any(i["code"] == "predecessor_missing" for i in moved["validation"]["issues"])
    # B4 Bug 3：有向冲突 predecessor_inactive 只挂在违规的后序第 3 道抽屉上，不挂在被替换的前序第 2 道抽屉上。
    assert any(i["code"] == "predecessor_inactive" for i in _task(moved, 3)["issues"])
    assert not any(i["code"] == "predecessor_inactive" for i in _task(moved, 2)["issues"])

    # B4 Bug 3：有向冲突 precedence_violation 同样只挂在违规后序第 3 道抽屉上，不挂在无辜前序第 1 道抽屉上。
    inverted = _move(case, moved, 3, "2026-09-09T08:00:00", cascade=False, key="r6a4-casc-inv-01")
    assert any(i["code"] == "precedence_violation" for i in _task(inverted, 3)["issues"])
    assert not any(i["code"] == "precedence_violation" for i in _task(inverted, 1)["issues"])


def test_merged_group_with_retired_middle_cascades_and_detects_split(trial_case):
    """R7-A1：2~4 道合并外协组经公开工艺同步替换第 3 道后，① 拖晚第 1 道勾顺延完整顺延 [2, 4, 5] 且不误报前序倒置；
    ② 单拖第 2 道时第 4 道准确关联第 2 道报 external_group_split。"""
    case = trial_case
    cand_ref, _ops = _merged_group_candidate(case, key="r7-a1")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T2','Heat','external')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T2')")
    case.conn.commit()
    payload = source_input(case.conn, "P1")
    t3_ref = template_op_ref(case.conn, 3, "P1")
    t2_type_ref = case.ref("op_type", "T2")
    payload["operations"] = [
        {**op, "op_type_ref": t2_type_ref} if op["ref"] == t3_ref else op for op in payload["operations"]
    ]
    process_command(case.conn, "P1", "source_confirm", payload, "r7-a1-source-001")
    sync_operations(case, "B1", "r7-a1-sync-000002")

    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="r7-a1-draft-0001")
    assert _task(draft, 3)["edit_context"]["can_change"] is False
    assert all(_task(draft, s)["edit_context"]["can_change"] is True for s in (1, 2, 4, 5))
    assert not any(
        i["code"] in ("precedence_violation", "external_group_split") for i in draft["validation"]["issues"]
    ), draft["validation"]

    moved = _move(case, draft, 1, "2026-09-10T08:00:00", cascade=True, key="r7-a1-cascade-01")
    cascaded_refs = [item["task_ref"] for item in moved["change_history"][-1]["cascaded"]]
    assert cascaded_refs == [_task(moved, s)["task_ref"] for s in (2, 4, 5)]
    assert (_task(moved, 2)["start"], _task(moved, 2)["end"]) == (_task(moved, 4)["start"], _task(moved, 4)["end"])
    assert _task(moved, 2)["start"] >= _task(moved, 1)["end"]
    assert _task(moved, 5)["start"] >= _task(moved, 4)["end"]
    assert not any(
        i["code"] in ("precedence_violation", "external_group_split") for i in moved["validation"]["issues"]
    ), moved["validation"]

    split = _move(case, moved, 2, "2026-09-11T08:00:00", cascade=False, key="r7-a1-split-0001")
    splits = [i for i in split["validation"]["issues"] if i["code"] == "external_group_split"]
    assert [(i["task_ref"], i["related_task_ref"]) for i in splits] == [
        (_task(split, 4)["task_ref"], _task(split, 2)["task_ref"])
    ]
    # B4 Bug 3：对称冲突 external_group_split 挂入两端任务（第 2 道与第 4 道）抽屉。
    assert any(i["code"] == "external_group_split" for i in _task(split, 4)["issues"])
    assert any(i["code"] == "external_group_split" for i in _task(split, 2)["issues"])
    assert not any(
        i["code"] == "precedence_violation" and i.get("task_ref") == _task(split, 4)["task_ref"]
        for i in split["validation"]["issues"]
    ), split["validation"]


def test_unarranged_started_successor_reports_predecessor_inactive_on_create_and_save(trial_case):
    """R7-A2：旧候选第 3 道缺料无槽、第 2 道工艺同步替换、补料后第 3 道报工并暂停，从旧候选建稿与普通保存均报
    predecessor_inactive、constraints_status == 'blocked' 并关联第 2 道背景卡。"""
    case = trial_case
    batch_command(case, "B1", quantity=2)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    op3 = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US // 2)
    for seq in (1, 2, 3):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',?,'T1','Turning','internal',0,1800000000)", (seq,),
        )
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    op3_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?", (str(op3),)).fetchone()[0]
    b1_ref = case.ref("batch", "B1")

    def _set_material(avail, row_key=None):
        with TransactionManager(case.conn).transaction():
            scope = BatchFactScope(
                BatchFacts(case.conn, material_day=date.today().isoformat()),
                command=True, mode="single_instance", target_ref=b1_ref,
            )
            WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
                "removed_keys": [], "rows": [{
                    "row_key": row_key, "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 2, "available_quantity": avail, "operation_ref": op3_ref, "arrivals": [],
                }],
            }))

    _set_material(0)
    mat_id = case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='B1'").fetchone()[0]
    accepted = case.accept(
        key="r7-a2-old-run-01",
        settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-25", material_strategy="stage"),
    )
    old_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old_run is not None and old_run["state"] == "partial", old_run
    old_cand = old_run["candidates"][0]["candidate_ref"]

    revise_template_hours(case.conn, "r7-a2-rev-000001", {2: {"unit_hours": 1.0}})
    sync_operations(case, "B1", "r7-a2-sync-00001")
    _set_material(2, row_key=material_row_key(b1_ref, mat_id))
    acc2 = case.accept(key="r7-a2-v1-run-001", settings=case.settings("B1", start_date="2026-09-09"))
    run2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(acc2["run_ref"], admit_claim=nullcontext(True))
    assert run2 is not None and run2["state"] == "complete", run2
    adopter = candidate_adoption_service(case.conn)
    cand2 = run2["candidates"][0]["candidate_ref"]
    v1 = adopter.adopt(cand2, adopter.preview(cand2)["write_context"]["write_token"], "r7-a2-adopt-0001", INTENT)["data"]["official_plan"]
    assert case.command(
        "create", case.task(v1["version"], op3),
        case.values(1, actual_start="2026-09-09T11:00:00", actual_end="2026-09-09T12:00:00",
                    effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", "M3"),
                    actual_operator_ref=case.ref("operator", "O3")),
    )["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 12, 0)).register_pause(
        op3_ref, {"reason": "等待确认", "declared_operator": "班长"}, request_key="r7-a2-pause-0001",
    )["result"] == "committed"

    draft = create(case, {"base": {"candidate_ref": old_cand}}, key="r7-a2-create-001")
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"], {"name": "R7-A2 unarranged started"}, draft["write_context"]["write_token"], "r7-a2-save-00001",
    ))
    for view in (draft, read_draft(case.conn, draft["draft_ref"]), saved):
        assert view["validation"]["constraints_status"] == "blocked", view["validation"]
        inactive = [i for i in view["validation"]["issues"] if i["code"] == "predecessor_inactive"]
        assert len(inactive) == 1, view["validation"]
        assert inactive[0]["severity"] == "blocker"
        assert inactive[0]["batch_id"] == "B1" and inactive[0]["operation_ref"] == op3_ref
        assert inactive[0]["related_task_ref"] == _task(view, 2)["task_ref"]
        assert "task_ref" not in inactive[0]
        assert not any(i["code"] == "predecessor_missing" for i in view["validation"]["issues"])
        # B4 Bug 3：无试调槽后序的 predecessor_inactive 留在全局问题表阻断，但绝不反挂到前序第 2 道单工序抽屉。
        assert not any(i["code"] == "predecessor_inactive" for i in _task(view, 2)["issues"])
