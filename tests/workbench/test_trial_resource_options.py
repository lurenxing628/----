"""Batch 6 T6：试调资源下拉按工种与授权过滤的后端口径与正式核对一致性回归测试。"""

from __future__ import annotations

import json

from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench.run.preflight_facts import PreflightFacts
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.trial_support import (
    create,
    read_draft,
    read_scenario,
    record_template_births,
    service,
    settle_part_template,
    sync_operations,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401


def test_trial_resource_options_match_preflight_checks_and_keep_invalid_current_value(trial_case):
    """T6 测试：
    - 未授权人员不在表里；
    - 技能未登记但有设备授权的人员在表里；已声明技能但缺该工种的人员不在表里；
    - 停用设备、无该工种能力的设备不在表里；停用人员不在表里；
    - 当前不合规的安排在任务投影里照常返回、不被清空，且任务带 op_type_ref；
    - 后端表与 PreflightChecks.resources() 对同一夹具全部 (op_type, machine, operator) 组合逐对一致；
    - 外协工种不进两张表；已保存方案的 resources 与 resources_json 不含这两张表。"""
    case = trial_case
    # 增加 T2（自制铣削）与 T_EXT（纯外协）
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T2','Milling','internal')")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','Plating','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T_EXT')")
    # M1: active, 支持 T1 & T2
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    # M2: active, 仅支持 T1
    # M3: inactive, 支持 T1（停用设备不应出现）
    case.conn.execute("UPDATE Machines SET status='inactive' WHERE machine_id='M3'")
    # M4: active, 支持 T2 但无任何人员授权（表里设备在，人员列表为空）
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M4','Mill 4','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M4','T2')")

    # 人员资格与授权：
    # O1: skills_declared=None（未登记技能）+ 授权 M1 -> 对 M1 的 T1 和 T2 都合格
    # O2: skills_declared=1，仅登记 T1 + 授权 M1、M2 -> 对 M1/M2 的 T1 合格，对 M1 的 T2 不合格
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O2',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    # O3: 停用，虽然有 M3 授权且补授 M1 授权 -> 不应出现在任何表里
    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O3'")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O3','M1')")
    # O4: active，技能登记 T1 & T2，但没有任何设备授权 -> 不应出现在任何表里
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O4','Operator 4','active')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O4',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O4','T1')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O4','T2')")

    # 按工艺模板建第 1 道 T1（自制）、第 2 道 T2（自制）、第 3 道 T_EXT（纯外协）
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
        "VALUES ('P1',1,'T1','Turning','internal',0,1), ('P1',2,'T2','Milling','internal',0,1)"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,setup_hours,unit_hours) "
        "VALUES ('P1',3,'T_EXT','Plating','external','S1',1,0,0)"
    )
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    op_t1, op_t2, op_ext = sync_operations(case, "B1", "res-opt-sync-0001")
    # 故意让 op_t2 当前安排挂不合规的 M3（已停用）与 O4（无授权），验证任务投影不清空当前值
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": op_t1,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": op_t2,
                "machine_id": "M3",
                "operator_id": "O4",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T14:00:00",
            },
            {
                "op_id": op_ext,
                "machine_id": None,
                "operator_id": None,
                "start_time": "2026-09-09T14:00:00",
                "end_time": "2026-09-10T14:00:00",
            },
        ],
    )
    case.conn.commit()

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="res-opt-create-01")

    t1_ref = case.ref("op_type", "T1")
    t2_ref = case.ref("op_type", "T2")
    text_ref = case.ref("op_type", "T_EXT")
    m_refs = {mid: case.ref("machine", mid) for mid in ("M1", "M2", "M3", "M4")}
    o_refs = {oid: case.ref("operator", oid) for oid in ("O1", "O2", "O3", "O4")}

    # 任务投影带 op_type_ref，且不合规当前值不被清空
    by_seq = {t["sequence"]: t for t in draft["tasks"]}
    assert by_seq[1]["op_type_ref"] == t1_ref
    assert by_seq[2]["op_type_ref"] == t2_ref
    assert by_seq[2]["machine_ref"] == m_refs["M3"]
    assert by_seq[2]["operator_ref"] == o_refs["O4"]
    assert by_seq[3]["op_type_ref"] == text_ref

    res = draft["resources"]
    by_type = res["machines_by_op_type"]
    by_type_machine = res["operators_by_op_type_machine"]
    # 只含参与自制工种，不含纯外协工种
    assert set(by_type) == {t1_ref, t2_ref}
    assert set(by_type_machine) == {t1_ref, t2_ref}

    assert by_type[t1_ref] == [m_refs["M1"], m_refs["M2"]]
    assert by_type[t2_ref] == [m_refs["M1"], m_refs["M4"]]
    assert by_type_machine[t1_ref] == {
        m_refs["M1"]: [o_refs["O1"], o_refs["O2"]],
        m_refs["M2"]: [o_refs["O2"]],
    }
    assert by_type_machine[t2_ref] == {
        m_refs["M1"]: [o_refs["O1"]],
        m_refs["M4"]: [],
    }

    # 与 PreflightChecks.resources() 逐对一致
    with ledger_read_snapshot(case.conn) as ledger:
        checks = PreflightFacts(case.conn, ledger=ledger).checks()
    by_type = draft["resources"]["machines_by_op_type"]
    by_type_machine = draft["resources"]["operators_by_op_type_machine"]
    for op_type_id, op_type_ref in (("T1", t1_ref), ("T2", t2_ref)):
        assert checks.eligible_machines(op_type_id) == tuple(
            mid for mid in checks.catalogs["machine"] if checks.machine_fits(op_type_id, mid)
        )
        for mid, mref in m_refs.items():
            assert (mref in by_type[op_type_ref]) == checks.machine_fits(op_type_id, mid)
            authorized = set(checks.authorized_operators_for_machine(mid))
            for oid, oref in o_refs.items():
                listed = mref in by_type_machine[op_type_ref] and oref in by_type_machine[op_type_ref][mref]
                issues = checks.resources(
                    {"source": "internal", "op_type_id": op_type_id, "machine_id": mid, "operator_id": oid}
                )
                assert listed == (issues == []), (op_type_id, mid, oid, listed, issues)
                if oid in authorized:
                    operator_issues = [
                        item["code"]
                        for item in issues
                        if item["code"] in ("operator_missing", "operator_skill_missing", "machine_authorization_missing")
                    ]
                    assert checks.operator_fits_authorized_machine(op_type_id, oid) == (not operator_issues)
    assert checks.eligible_machines("T_EXT") == ()

    # 已保存方案的 resources 与 resources_json 不含这两张表
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"],
        {"name": "Resource options check"},
        draft["write_context"]["write_token"],
        "res-opt-save-0001",
    ))
    assert "machines_by_op_type" not in saved["resources"]
    assert "operators_by_op_type_machine" not in saved["resources"]
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    assert "machines_by_op_type" not in reopened["resources"]
    assert "operators_by_op_type_machine" not in reopened["resources"]
    raw_res = json.loads(
        case.conn.execute(
            "SELECT resources_json FROM WorkbenchTrialScenarios WHERE scenario_ref=?",
            (saved["scenario_ref"],),
        ).fetchone()[0]
    )
    assert set(raw_res) == {"machines", "operators", "authorizations", "op_types"}
    # R12 #16：编辑池只为能改的行枚举；整批钉死后三道都不能改，两张表为空。
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()
    pinned = read_draft(case.conn, draft["draft_ref"])
    assert not any(task["edit_context"]["can_change"] for task in pinned["tasks"])
    assert (pinned["resources"]["machines_by_op_type"], pinned["resources"]["operators_by_op_type_machine"]) == ({}, {})


def test_authorized_operators_preserve_catalog_order_and_keep_empty_machine_key(trial_case):
    """A18 + Group 8：authorized_operators_for_machine 严格按 Operators 目录保序，
    且候选设备对当前工种无合格人员时 operators_by_op_type_machine 保留该设备键为空列表。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T2','Milling','internal')")
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M4','Mill 4','active')")
    for mid in ("M4", "M2", "M1"):
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (mid,))
    case.conn.execute("UPDATE Machines SET status='inactive' WHERE machine_id='M3'")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M3','T2')")
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O0','Operator 0','active')")
    # 故意按与 Operators 目录相反的顺序向 M1 插入授权边
    for oid in ("O3", "O2", "O0"):
        case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,'M1')", (oid,))
    # O2 仅声明 T1 技能，因此 M2 虽有授权人员 O2，但对 T2 没有任何合格人员
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O2',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1')")
    op_t2 = case.operation("B1", seq=2, op_type_id="T2", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op_t2, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()

    with ledger_read_snapshot(case.conn) as ledger:
        checks = PreflightFacts(case.conn, ledger=ledger).checks()
    catalog_order = list(checks.catalogs["operator"])
    assert checks.authorized_operators_for_machine("M1") == tuple(
        oid for oid in catalog_order if oid in {"O0", "O1", "O2", "O3"}
    )
    assert checks.authorized_operators_for_machine("M4") == ()
    machine_order = list(checks.catalogs["machine"])
    for op_type_id in ("T1", "T2", "NO_SUCH_OP"):
        expected_machines = tuple(mid for mid in machine_order if checks.machine_fits(op_type_id, mid))
        assert checks.eligible_machines(op_type_id) == expected_machines
        for mid in machine_order:
            for oid in checks.authorized_operators_for_machine(mid):
                res_issues = checks.resources(
                    {"source": "internal", "op_type_id": op_type_id, "machine_id": mid, "operator_id": oid}
                )
                operator_issues = [
                    item["code"]
                    for item in res_issues
                    if item["code"] in ("operator_missing", "operator_skill_missing", "machine_authorization_missing")
                ]
                assert checks.operator_fits_authorized_machine(op_type_id, oid) == (not operator_issues)
    # 人员没填或不在人员目录只报人员缺失；设备没填或不在设备目录不判设备授权。
    for oid in (None, "NO_SUCH_OPERATOR"):
        assert [
            item["code"]
            for item in checks.resources(
                {"source": "internal", "op_type_id": "T1", "machine_id": "M1", "operator_id": oid}
            )
        ] == ["operator_missing"]
    for mid in (None, "NO_SUCH_MACHINE"):
        assert [
            item["code"]
            for item in checks.resources(
                {"source": "internal", "op_type_id": "T1", "machine_id": mid, "operator_id": "O1"}
            )
        ] == ["machine_missing"]

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="res-opt-order-01")
    t2_ref = case.ref("op_type", "T2")
    by_tm = draft["resources"]["operators_by_op_type_machine"][t2_ref]
    m1_ref, m2_ref, m4_ref = (case.ref("machine", mid) for mid in ("M1", "M2", "M4"))
    assert set(by_tm) == {m1_ref, m2_ref, m4_ref}
    assert by_tm[m2_ref] == []
    assert by_tm[m4_ref] == []
