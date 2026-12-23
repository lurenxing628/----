"""可被 aps-solver 准入的合成 ``CMD_SOLVE`` 请求：按批次数与每批工序数确定地铺开，供求解进程宿主的生命周期测试使用。

形状照搬 ``solver_go/internal/search/search_test.go`` 的 ``scenarioRequest``：三台机台、三名人员（人员 k 是机台 k 的主授权且熟练，
其余组合普通授权）；机台 0 只做工种 0、机台 2 只做工种 1、机台 1 两种都做；每日 08:00-17:00，视界从 2026-09-09 08:00 起
``days`` 天。每批 ``ops_per_batch`` 道串行自制工序，工种按批次交替，工时 1-5 小时、交期 09-09 起 4 天轮转、优先级三档轮转，
都由下标确定。默认 ``improve`` + 深入档：一次求解跑满 1168 次逻辑解码，规模足够时持续数秒并写出多帧进度。
"""

from core.infrastructure import wire_codec

HOUR_US = 3_600_000_000
DAY_US = 24 * HOUR_US
DAY0 = 20705  # 2026-09-09 的纪元日
DAY_BASE_US = DAY0 * DAY_US


def synthetic_solve_request(
    batches: int,
    ops_per_batch: int,
    *,
    days: int = 20,
    algo_mode: int = wire_codec.SOLVE_ALGO_IMPROVE,
    search_depth_tier: int = wire_codec.SOLVE_DEPTH_DEEP,
) -> wire_codec.SolveRequest:
    machine = wire_codec.CalMachineRow(wire_codec.CAL_RESOURCE_ACTIVE)
    operator = wire_codec.CalOperatorRow(wire_codec.CAL_RESOURCE_ACTIVE, wire_codec.CAL_SHIFT_NONE, 0, 1)
    authorizations = [
        wire_codec.SolveAuthorizationRow(
            m, o, m == o, wire_codec.SOLVE_SKILL_EXPERT if m == o else wire_codec.SOLVE_SKILL_NORMAL
        )
        for m in range(3)
        for o in range(3)
    ]
    solve_batches, solve_ops, solve_preds = [], [], []
    for b in range(batches):
        solve_batches.append(
            wire_codec.SolveBatchRow(b % 3, True, DAY0 + b % 4, False, 0, DAY_BASE_US + 8 * HOUR_US, False, False, 0)
        )
        for k in range(ops_per_batch):
            i = len(solve_ops)
            solve_ops.append(
                wire_codec.SolveOpRow(
                    batch_idx=b,
                    op_id=10 * (i + 1),
                    seq=k + 1,
                    ref_rank=i,
                    order_rank=i,
                    role=wire_codec.SOLVE_OP_PENDING,
                    external=False,
                    point_eligible=False,
                    has_work_type=True,
                    work_type_idx=b % 2,
                    has_ext_group=False,
                    ext_group_idx=0,
                    has_piece=False,
                    piece_idx=0,
                    has_machine=False,
                    machine_idx=0,
                    has_operator=False,
                    operator_idx=0,
                    work_us=HOUR_US * (1 + (7 * b + 3 * k) % 5),
                    has_material_day=False,
                    material_day=0,
                    has_exec_release=False,
                    exec_release_us=0,
                    has_first_start=False,
                    first_start_us=0,
                    pred_count=1 if k > 0 else 0,
                )
            )
            if k > 0:
                solve_preds.append(wire_codec.SolvePredRow(i - 1))
    return wire_codec.SolveRequest(
        algo_mode=algo_mode,
        search_depth_tier=search_depth_tier,
        objective=wire_codec.SOLVE_OBJ_MIN_OVERDUE,
        dispatch_mode=wire_codec.SOLVE_DISPATCH_SGS,
        sort_strategy=wire_codec.SOLVE_SORT_PRIORITY,
        dispatch_rule=wire_codec.SOLVE_RULE_SLACK,
        auto_assign=True,
        priority_weight=160,
        due_weight=160,
        machine_count=3,
        operator_count=3,
        cal_first_day=DAY0 - 1,
        cal_last_day=DAY0 + days,
        window_start_us=DAY_BASE_US + 8 * HOUR_US,
        window_end_excl_us=DAY_BASE_US + days * DAY_US,
        cal_period_sets=[wire_codec.CalPeriodSetRow(1)],
        cal_periods=[wire_codec.CalPeriodRow(480, 1020)],
        cal_machines=[machine, machine, machine],
        cal_operators=[operator, operator, operator],
        qual_machine_types=[
            wire_codec.RcMachineTypeInputRow(0, 0),
            wire_codec.RcMachineTypeInputRow(1, 0),
            wire_codec.RcMachineTypeInputRow(1, 1),
            wire_codec.RcMachineTypeInputRow(2, 1),
        ],
        solve_authorizations=authorizations,
        qual_operators=[wire_codec.RcOperatorInputRow(False)] * 3,
        solve_batches=solve_batches,
        solve_ops=solve_ops,
        solve_preds=solve_preds,
    )
